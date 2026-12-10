"""本地测试数据生成器：功能样书与基准流。

全部内容在本机生成，只使用 XML 基本内建字符引用（数字字符引用
&#nnnn; / &#xhhhh;），不依赖任何外部实体或网络。
"""

import random
from typing import Dict, List, Optional, Tuple

from . import namespaces

# 多语种文字（UTF-8 直写）+ 用数字字符引用表达的同一批字符
SAMPLES = [
    ("中文样书", "&#20013;&#25991;&#26679;&#20070;"),
    ("Βιβλίο", "&#914;&#953;&#946;&#955;&#943;&#959;"),      # 希腊语
    ("Книга", "&#1050;&#1085;&#1080;&#1075;&#1072;"),          # 俄语
    ("مكتبة", "&#1605;&#1603;&#1578;&#1576;&#1577;"),          # 阿拉伯语
    ("日本語の本", "&#26085;&#26412;&#35486;&#12398;&#26412;"),
    ("한국어 책", "&#54620;&#44397;&#50612; &#52293;"),
    ("café &amp; tea", "caf&#233; &amp; tea"),
    ("emoji 📚", "emoji &#128218;"),
]


def functional_envelopes() -> List[bytes]:
    """两个馆的功能样书封套，覆盖全部前缀/归属场景。"""
    env1 = (
        '<envelope id="env-A">\n'
        # 不同前缀指向同一归属
        '  <a:record xmlns:a="urn:loan:alpha" id="A-1" kind="reserve">\n'
        '    <a:title>同馆不同前缀之一 &#20013;&#25991; 中文</a:title>\n'
        '  </a:record>\n'
        '  <x:record xmlns:x="urn:loan:alpha" id="A-2" kind="reserve">\n'
        '    <x:title>同馆不同前缀之二 Βιβλίο &#914;</x:title>\n'
        '  </x:record>\n'
        # 默认命名空间也是甲馆
        '  <record xmlns="urn:loan:alpha" id="A-3" kind="preview">\n'
        '    <title>预览不扣余量 caf&#233;</title>\n'
        '  </record>\n'
        # 同一前缀在子段改指他馆
        '  <p:record xmlns:p="urn:loan:alpha" id="A-4" kind="reserve">\n'
        '    <p:title>外层甲馆</p:title>\n'
        '    <p:record xmlns:p="urn:loan:beta" id="B-1" kind="reserve">\n'
        '      <p:title>同前缀改指乙馆 &#1050;&#1085;&#1080;&#1075;&#1072;</p:title>\n'
        '    </p:record>\n'
        '  </p:record>\n'
        # 默认归属在子段切换到乙馆
        '  <record xmlns="urn:loan:alpha" id="A-5" kind="reserve">\n'
        '    <title>外层默认甲馆</title>\n'
        '    <record xmlns="urn:loan:beta" id="B-2" kind="reserve">\n'
        '      <title>内层默认切乙馆 مكتبة &#1605;</title>\n'
        '    </record>\n'
        '  </record>\n'
        # 同一书名、字符引用与直写混排
        '  <a:record xmlns:a="urn:loan:alpha" id="A-6" kind="reserve">\n'
        '    <a:title>同名书 &#26085;&#26412;&#35486; 日本語</a:title>\n'
        '  </a:record>\n'
        '  <b:record xmlns:b="urn:loan:beta" id="B-3" kind="reserve">\n'
        '    <b:title>同名书 &#26085;&#26412;&#35486; 日本語</b:title>\n'
        '  </b:record>\n'
        # 未登记馆：合法拒收
        '  <z:record xmlns:z="urn:loan:ghost" id="G-1" kind="reserve">\n'
        '    <z:title>未知馆拒收</z:title>\n'
        '  </z:record>\n'
        '</envelope>\n'
    ).encode("utf-8")
    env2 = (
        '<envelope id="env-B">\n'
        '  <b:record xmlns:b="urn:loan:beta" id="B-4" kind="reserve">\n'
        '    <b:title>第二封套乙馆 📚 &#128218;</b:title>\n'
        '  </b:record>\n'
        '  <b:record xmlns:b="urn:loan:beta" id="B-5" kind="preview">\n'
        '    <b:title>预览 한국어 &#54620;</b:title>\n'
        '  </b:record>\n'
        '</envelope>\n'
    ).encode("utf-8")
    return [env1, env2]


class BenchmarkSpec:
    """20 馆 / 1.8 万标签的基准数据规格。"""

    def __init__(self, seed: int = 20261210,
                 libraries: Optional[List[namespaces.Library]] = None,
                 target_start_tags: int = 18000,
                 max_title_bytes: int = 4096):
        self.rng = random.Random(seed)
        self.libraries = libraries or list(namespaces.BENCH_LIBRARIES)
        self.target_start_tags = target_start_tags
        self.max_title_bytes = max_title_bytes
        # 每馆 600 条余量：前 600 留书，之后合法拒收，演示零余量拒收
        self.quotas = {lib.uri: 600 for lib in self.libraries}

    def build_envelopes(self) -> List[Tuple[str, bytes]]:
        """返回 [(envelope_id, bytes)]，起始标签总数约为 target。"""
        records_per_env = 150
        # record 起始 + title 起始 + envelope 起始
        tags_per_record = 2
        total_records = (self.target_start_tags - 1) // tags_per_record
        env_count = (total_records + records_per_env - 1) // records_per_env
        prefixes = ["ns", "lib", "p", "q", "cat"]

        out: List[Tuple[str, bytes]] = []
        serial = 0
        for env_idx in range(env_count):
            chosen = self.rng.choice(prefixes)
            lines = [
                     f'<envelope id="bench-{env_idx:03d}">']
            for _ in range(records_per_env):
                lib = self.libraries[serial % len(self.libraries)]
                serial += 1
                # 偶发改用默认命名空间或别的前缀，URI 不变则归属不变
                use_default = self.rng.random() < 0.15
                alt_prefix = self.rng.choice(prefixes)
                kind = "preview" if self.rng.random() < 0.05 else "reserve"
                if use_default:
                    head = (f'<record xmlns="{lib.uri}" '
                            f'id="R{serial:06d}" kind="{kind}">')
                    t_open, t_close = "<title>", "</title>"
                else:
                    head = (f'<{chosen}:record xmlns:{chosen}="{lib.uri}" '
                            f'id="R{serial:06d}" kind="{kind}">')
                    t_open = f"<{chosen}:title>"
                    t_close = f"</{chosen}:title>"
                lines.append("  " + head)
                lines.append("    " + t_open + self._title(serial) + t_close)
                lines.append(f"  </{'' if use_default else chosen + ':'}record>")
            lines.append("</envelope>")
            out.append((f"bench-{env_idx:03d}",
                        ("\n".join(lines) + "\n").encode("utf-8")))
        return out

    def _title(self, serial: int) -> str:
        literal, referenced = self.rng.choice(SAMPLES)
        # 长尾：约 5% 接近 4096 B，其余较短
        if self.rng.random() < 0.05:
            target = self.max_title_bytes
        else:
            target = self.rng.randint(16, 256)
        unit = f"{literal}|{referenced}|{serial:06d}|"
        unit_b = unit.encode("utf-8")
        repeats = max(1, target // max(1, len(unit_b)))
        title = unit * repeats
        # 裁剪到字节上限（按 UTF-8 字节边界回退）
        encoded = title.encode("utf-8")[: self.max_title_bytes]
        return encoded.decode("utf-8", "ignore")


def choose_cuts(envelope: bytes, rng: random.Random, count: int = 3) -> List[int]:
    """在标签内部选切断点：优先落在 '<...>' 标签文本里（含 xmlns 声明）。"""
    tag_spans: List[Tuple[int, int]] = []
    i = 0
    while True:
        lt = envelope.find(b"<", i)
        if lt < 0:
            break
        gt = envelope.find(b">", lt)
        if gt < 0:
            break
        if gt - lt >= 8:  # 足够在标签内部下刀
            tag_spans.append((lt, gt))
        i = gt + 1
    rng.shuffle(tag_spans)
    cuts = []
    for lt, gt in tag_spans:
        cut = rng.randint(lt + 1, gt - 1)
        cuts.append(cut)
        if len(cuts) == count:
            break
    return sorted(cuts)
