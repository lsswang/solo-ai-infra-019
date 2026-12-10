# 馆际借阅台：增量 XML 标签 / 归属 / 拒收 / 封套定位

两个联盟馆导出 UTF-8 编码的 XML 样书记录，在本机增量处理。身份以命名空间
URI 为准（前缀只是简称），留书与否由可识别的登记馆及其余量决定。

## 需求映射

| 题目要求 | 实现位置 |
| --- | --- |
| 标签先列出，封套断开可继续读 | `StreamParser` 增量 Expat；起始标签在其 `>` 抵达即发 `TagVisible` |
| 标签结束符/命名声明跨段仍可见 | 扫描缓冲跨块保留；只喂 Expat 未见过的新字节，半段标签不重复喂入 |
| 不同前缀同一归属、同前缀子段改指他馆、默认归属切换 | 命名空间 URI 识别（`namespaces.py` + Expat namespace 模式） |
| 字符引用与多语种文字 | 仅用 XML 内建数字字符引用，Expat 解码；见 `datagen.SAMPLES` |
| 确切归属由登记馆 + 余量决定 | `LoanDesk._finish_record` |
| 合法拒收（未知馆 / 零余量 / XML 错误） | `Rejected`（业务层）、`ParseRefused`（XML 层） |
| 完整封套结束位置 | `EnvelopeComplete.end_offset`，驱动层记录闭标签 `>` 位置 |
| 缺尾恢复、重进程重放不重复身份 | `StreamParser.reconnect()` + `Checkpoint`（封套级与记录级幂等） |
| 同书名不同馆可单独查询 | 检查点键为 `(owner_uri, record_id)` |
| 预览不留书 | `kind="preview"` 走 `PreviewObserved`，不扣余量、不入确认集合 |
| 逐事件与逐文件完整解析参照对应 | `reference.py`（独立 ElementTree 实现），测试 `ReferenceParityTests` |
| 1.8 万标签 / 20 馆 / 4096 B 长文字 / 断三回 / 两种块大小各三回合 | `bin/benchmark.py` |

## 架构

```
loan_desk/
  events.py      输出事件（标签可见、归属、留书、预览、拒收、封套完成/截断）
  namespaces.py  联盟名册：URI -> 馆，前缀不作为身份
  checkpoint.py  已确认身份与已完成封套的本机 JSON 检查点
  parser.py      增量流解析器（封套扫描 + 每封套独立 Expat + 偏移标记）
  desk.py        单封套状态机：归属判定、余量扣减、拒收/预览
  reference.py   参照实现：ElementTree 逐文件完整解析
  datagen.py     功能样书与基准数据生成器（仅本地、仅内建字符引用）
bin/
  runner.py      联机 / 重放 / 完整解析三种运行模式
  benchmark.py   性能与 RSS 基准
tests/
  test_loan_desk.py  21 个单元/场景/一致性测试
```

### 关键解析机制

* 每个 `<envelope>` 是自包含良构 XML 文档，交给独立的 Expat 增量解析器；
  封套之间由轻量字节扫描接力，扫描状态跨 feed 保留，因此 1 B 块也能识别
  跨段的封套头、半段标签与命名声明。
* pyexpat 的 `CurrentByteIndex` 在回调时刻不包含当前标签，且挂起期间停在
  旧值。解析器因此在驱动层自行记录 `<` / `>` 的封套内相对偏移（含跨块
  保留），标签原文从有界滚动尾窗切片获得，不依赖 Expat 索引。
* Expat 不会替调用方保留未消费输入：解析器维护“已喂入/已确认”两个游标，
  挂起的半段标签只在后续 feed 中补喂新字节，绝不重复喂入。
* 流末尾用 `Parse(b"", True)` 冲刷挂起的闭标签；仍无法闭合则发
  `EnvelopeTruncated`，等待对端从封套头重发。

## 运行

```bash
# 功能测试（含跨块模糊一致性、参照路径一致性）
python3 -m unittest discover -s tests -v

# 联机/重放/参照三种模式
python3 -m bin.runner stream --data DIR --block 1 --checkpoint cp.json
python3 -m bin.runner replay --data DIR --block 8192 --checkpoint cp.json
python3 -m bin.runner full   --data DIR

# 性能基准（退出码 0 表示同时满足 23 s 与 100 MiB 约束）
python3 bin/benchmark.py --rounds 3 --out bench.json
```

流数据目录约定：`NNN-envelope.xml` 为完整封套，同名 `NNN-envelope.part`
为缺尾片段；重放时先送片段、`reconnect()`，再送完整封套，重发字节计入
`repeated_bytes`。

## 最近一次基准结果（本机）

| 块大小 | 单轮耗时 | 首次标签可见 | RSS 峰值 |
| --- | --- | --- | --- |
| 1 B ×3 回合 | ≈ 2.5 s | 0.06–0.11 ms | ≤ 20.8 MiB |
| 8192 B ×3 回合 | ≈ 0.16 s | ≈ 0.05 ms | ≤ 20.8 MiB |

约束为单轮 ≤ 23 s、RSS ≤ 100 MiB；合法恢复的重复读取字节为 451,725 B
（3 个封套各断 3 回后的重发量）。RSS 由后台线程采样，不进入解析热路径。
