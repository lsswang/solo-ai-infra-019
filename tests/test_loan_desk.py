"""功能测试：覆盖题目列出的全部场景。

直接用 unittest 运行：python -m unittest discover -s tests -v
"""

import os
import random
import sys
import tempfile
import unittest
from collections import Counter

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from loan_desk import Checkpoint, StreamParser, namespaces  # noqa: E402
from loan_desk.datagen import (  # noqa: E402
    BenchmarkSpec,
    choose_cuts,
    functional_envelopes,
)
from loan_desk.events import (  # noqa: E402
    EnvelopeComplete,
    Held,
    PreviewObserved,
    Rejected,
    TagVisible,
)
from loan_desk.reference import parse_envelope_file  # noqa: E402

ALPHA = namespaces.ALPHA.uri
BETA = namespaces.BETA.uri
BLOCKS = (1, 2, 3, 5, 7, 13, 64, 1000, 8192)


def run_stream(envelopes, block, quotas, cp=None):
    cp = cp or Checkpoint(None)
    events = []
    parser = StreamParser(quotas, cp, events.append)
    for env in envelopes:
        for i in range(0, len(env), block):
            parser.feed(env[i:i + block])
    parser.close()
    return events, cp, quotas


class TagVisibilityTests(unittest.TestCase):
    def test_tag_visible_before_envelope_end(self):
        """标签结束符 '>' 抵达即可见，不必等封套尾部，跨段同样成立。"""
        env = functional_envelopes()[0]
        for block in BLOCKS:
            events, _, _ = run_stream([env], block, {ALPHA: 99, BETA: 99})
            tags = [e for e in events if isinstance(e, TagVisible)]
            completes = [e for e in events if isinstance(e, EnvelopeComplete)]
            self.assertTrue(tags)
            self.assertEqual(len(completes), 1)
            # 每个标签的偏移都严格早于封套结束位置
            end = completes[0].end_offset
            self.assertTrue(all(t.offset < end for t in tags))

    def test_tag_split_across_chunks(self):
        """标签结束符和命名声明跨段时，完整标签在尾部抵达前可见。"""
        env = functional_envelopes()[0]
        rng = random.Random(11)
        cut = choose_cuts(env, rng, 1)[0]
        events, _, _ = run_stream([env[:cut]], 1, {ALPHA: 99, BETA: 99})
        # 断点前最后一个可见标签的原文必须是完整的（以 '>' 结尾）
        tags = [e for e in events if isinstance(e, TagVisible)]
        self.assertTrue(tags)
        self.assertTrue(all(e.raw_tag.endswith(">") for e in tags))

    def test_raw_tag_preserves_namespace_declaration(self):
        env = functional_envelopes()[0]
        events, _, _ = run_stream([env], 4, {ALPHA: 99, BETA: 99})
        tags = [e for e in events if isinstance(e, TagVisible)]
        with_ns = [t for t in tags if "xmlns" in t.raw_tag]
        self.assertTrue(with_ns)
        self.assertIn('xmlns:a="urn:loan:alpha"', with_ns[0].raw_tag)


class OwnershipTests(unittest.TestCase):
    def setUp(self):
        self.envs = functional_envelopes()

    def test_different_prefix_same_owner(self):
        events, _, _ = run_stream(self.envs, 8192, {ALPHA: 99, BETA: 99})
        owners = {e.record_id: e.owner_uri
                  for e in events if e.kind == "owner-resolved"}
        self.assertEqual(owners["A-1"], ALPHA)
        self.assertEqual(owners["A-2"], ALPHA)

    def test_same_prefix_rebound_to_other_library(self):
        events, _, _ = run_stream(self.envs, 1, {ALPHA: 99, BETA: 99})
        owners = {e.record_id: e.owner_uri
                  for e in events if e.kind == "owner-resolved"}
        self.assertEqual(owners["A-4"], ALPHA)
        self.assertEqual(owners["B-1"], BETA)  # 前缀仍为 p，URI 已改指乙馆

    def test_default_namespace_switch(self):
        events, _, _ = run_stream(self.envs, 3, {ALPHA: 99, BETA: 99})
        owners = {e.record_id: e.owner_uri
                  for e in events if e.kind == "owner-resolved"}
        self.assertEqual(owners["A-5"], ALPHA)
        self.assertEqual(owners["B-2"], BETA)

    def test_character_references_and_multilingual(self):
        events, _, _ = run_stream(self.envs, 5, {ALPHA: 99, BETA: 99})
        titles = {e.record_id: e.title
                  for e in events if hasattr(e, "title")}
        self.assertIn("中文", titles["A-1"])
        self.assertIn("Βιβλίο", titles["A-2"])
        self.assertIn("Книга", titles["B-1"])
        self.assertIn("مكتبة", titles["B-2"])
        self.assertIn("📚", titles["B-4"])
        # 数字字符引用与直写同一字符，解析后归一
        self.assertEqual(titles["A-6"].count("日本語"), 2)

    def test_same_title_other_library_is_separate_book(self):
        events, _, quotas = run_stream(
            self.envs, 7, {ALPHA: 99, BETA: 99})
        held = [e for e in events if isinstance(e, Held)]
        pair = [h for h in held if h.title.startswith("同名书")]
        self.assertEqual(len(pair), 2)
        self.assertEqual({h.owner_uri for h in pair}, {ALPHA, BETA})


class QuotaAndRejectTests(unittest.TestCase):
    def setUp(self):
        self.envs = functional_envelopes()

    def test_quotas_consumed_per_owner(self):
        events, _, quotas = run_stream(
            self.envs, 64, {ALPHA: 4, BETA: 2})
        self.assertEqual(quotas[ALPHA], 0)
        self.assertEqual(quotas[BETA], 0)

    def test_preview_never_holds(self):
        events, _, quotas = run_stream(
            self.envs, 64, {ALPHA: 4, BETA: 2})
        previews = [e for e in events if isinstance(e, PreviewObserved)]
        self.assertEqual(len(previews), 2)
        # 预览记录 id 为 A-3 / B-5，均未出现在留书集合
        held_ids = {e.record_id for e in events if isinstance(e, Held)}
        self.assertNotIn("A-3", held_ids)
        self.assertNotIn("B-5", held_ids)

    def test_zero_quota_rejects_without_affecting_other_library(self):
        env = (
            '<envelope id="z">'
            '<a:record xmlns:a="urn:loan:alpha" id="X1" kind="reserve">'
            '<a:title>甲</a:title></a:record>'
            '<b:record xmlns:b="urn:loan:beta" id="Y1" kind="reserve">'
            '<b:title>乙</b:title></b:record>'
            '</envelope>'
        ).encode("utf-8")
        events, _, quotas = run_stream(
            [env], 2, {ALPHA: 0, BETA: 3})
        rejected = [e for e in events if isinstance(e, Rejected)]
        held = [e for e in events if isinstance(e, Held)]
        self.assertEqual(len(rejected), 1)
        self.assertEqual(rejected[0].record_id, "X1")
        self.assertEqual(rejected[0].reason, "QUOTA_EXHAUSTED")
        self.assertEqual(len(held), 1)
        self.assertEqual(held[0].record_id, "Y1")
        self.assertEqual(quotas[BETA], 2)

    def test_unknown_library_rejected(self):
        events, _, _ = run_stream(
            self.envs, 64, {ALPHA: 4, BETA: 2})
        rejected = [e for e in events
                    if isinstance(e, Rejected)
                    and e.reason == "UNKNOWN_LIBRARY"]
        self.assertEqual(len(rejected), 1)
        self.assertEqual(rejected[0].record_id, "G-1")

    def test_switching_source_library_consumes_own_quota(self):
        """同一请求下只改标签来源馆，分别消耗对应馆余量。"""
        env = (
            '<envelope id="s">'
            '<a:record xmlns:a="urn:loan:alpha" id="S1" kind="reserve">'
            '<a:title>t</a:title></a:record>'
            '<a:record xmlns:a="urn:loan:beta" id="S2" kind="reserve">'
            '<a:title>t</a:title></a:record>'
            '</envelope>'
        ).encode("utf-8")
        quotas = {ALPHA: 2, BETA: 2}
        events, _, _ = run_stream([env], 1, quotas)
        held = [e for e in events if isinstance(e, Held)]
        self.assertEqual({h.owner_uri for h in held}, {ALPHA, BETA})
        self.assertEqual(quotas, {ALPHA: 1, BETA: 1})


class TruncationAndReplayTests(unittest.TestCase):
    def setUp(self):
        self.envs = functional_envelopes()

    def test_truncation_then_resend_no_duplicate_identity(self):
        rng = random.Random(7)
        cut = choose_cuts(self.envs[0], rng, 1)[0]
        cp_path = tempfile.mktemp(suffix=".json")

        cp = Checkpoint(cp_path)
        quotas = {ALPHA: 4, BETA: 2}
        leg1 = []
        parser = StreamParser(quotas, cp, leg1.append)
        part = self.envs[0][:cut]
        for i in range(0, len(part), 1):
            parser.feed(part[i:i + 1])
        parser.reconnect()
        self.assertIn("envelope-truncated",
                      Counter(e.kind for e in leg1))
        cp.flush()
        confirmed_leg1 = len(cp)

        # 新进程从封套头重发，再发第二封套
        cp2 = Checkpoint(cp_path)
        leg2 = []
        parser2 = StreamParser(quotas, cp2, leg2.append)
        for env in self.envs:
            for i in range(0, len(env), 1):
                parser2.feed(env[i:i + 1])
        parser2.close()
        cp2.flush()

        held = [e for e in leg1 + leg2 if isinstance(e, Held)]
        self.assertEqual(len(held), 6)  # 全程只留书 6 次
        self.assertEqual(quotas, {ALPHA: 0, BETA: 0})

        # 第三程完整重放：零业务副作用
        cp3 = Checkpoint(cp_path)
        fresh_quotas = {ALPHA: 4, BETA: 2}
        leg3 = []
        parser3 = StreamParser(fresh_quotas, cp3, leg3.append)
        for env in self.envs:
            for i in range(0, len(env), 5):
                parser3.feed(env[i:i + 5])
        parser3.close()
        self.assertFalse(any(
            e.kind in ("held", "rejected", "preview", "owner-resolved")
            for e in leg3))
        self.assertEqual(fresh_quotas, {ALPHA: 4, BETA: 2})
        self.assertEqual(len(cp3), confirmed_leg1 + 1)

    def test_three_cuts_three_reconnects(self):
        rng = random.Random(23)
        env = self.envs[0]
        cuts = choose_cuts(env, rng, 3)
        self.assertEqual(len(cuts), 3)
        cp = Checkpoint(None)
        quotas = {ALPHA: 99, BETA: 99}
        events = []
        parser = StreamParser(quotas, cp, events.append)
        prev = 0
        for cut in cuts:
            seg = env[prev:cut]
            for i in range(0, len(seg), 1):
                parser.feed(seg[i:i + 1])
            parser.reconnect()
            prev = 0  # 每次都从头重发
        # 最后一次完整重发
        for i in range(0, len(env), 1):
            parser.feed(env[i:i + 1])
        parser.close()
        truncations = sum(1 for e in events
                          if e.kind == "envelope-truncated")
        self.assertEqual(truncations, 3)
        completes = [e for e in events
                     if isinstance(e, EnvelopeComplete)]
        self.assertEqual(len(completes), 1)


class ReferenceParityTests(unittest.TestCase):
    def test_stream_matches_full_file_reference(self):
        """逐事件流式路径与逐文件完整解析参照路径的业务结果一致。"""
        envs = functional_envelopes()
        for block in (1, 7, 8192):
            cp_s = Checkpoint(None)
            q_s = {ALPHA: 4, BETA: 2}
            stream_events = []
            sp = StreamParser(q_s, cp_s, stream_events.append)
            for env in envs:
                for i in range(0, len(env), block):
                    sp.feed(env[i:i + block])
            sp.close()

            cp_r = Checkpoint(None)
            q_r = {ALPHA: 4, BETA: 2}
            ref_events = []
            for idx, env in enumerate(envs):
                path = tempfile.mktemp(suffix=f"-{idx}.xml")
                with open(path, "wb") as fh:
                    fh.write(env)
                parse_envelope_file(
                    path, f"env-{idx}", q_r, cp_r, ref_events.append)

            def business(evs):
                return sorted(
                    (e.kind,
                     getattr(e, "record_id", None),
                     getattr(e, "owner_uri", None),
                     getattr(e, "reason", None),
                     getattr(e, "title", None))
                    for e in evs
                    if e.kind in ("held", "rejected", "preview"))

            self.assertEqual(business(stream_events), business(ref_events),
                             f"block={block}")
            self.assertEqual(q_s, q_r)

    def test_envelope_end_offsets_point_at_closing_gt(self):
        env = functional_envelopes()[0]
        events, _, _ = run_stream([env], 3, {ALPHA: 99, BETA: 99})
        complete = next(e for e in events
                        if isinstance(e, EnvelopeComplete))
        # end_offset 恰为闭标签 '>' 的下一字节
        self.assertEqual(env[complete.end_offset - 11:complete.end_offset],
                         b"</envelope>")
        self.assertEqual(env[complete.end_offset:complete.end_offset + 1],
                         b"\n")

    def test_multiple_envelopes_in_single_chunk(self):
        """单块横跨多个封套时，结束位置不得被后续封套覆盖。"""
        data = (
            b'  <envelope id="a">'
            b'<r xmlns="urn:loan:alpha" id="1"><t>x</t></r>'
            b'</envelope>\n\n <envelope id="b"></envelope>  ')
        for block in (1, 2, 7, 64, 8192):
            events, _, _ = run_stream([data], block, {ALPHA: 9, BETA: 9})
            comps = [(e.envelope_id, e.offset, e.end_offset)
                     for e in events if isinstance(e, EnvelopeComplete)]
            self.assertEqual(len(comps), 2, (block, comps))
            for _eid, _off, end in comps:
                self.assertEqual(data[end - 11:end], b"</envelope>")
            self.assertEqual([c[0] for c in comps], ["a", "b"])


class XmlLevelTests(unittest.TestCase):
    def test_undefined_entity_refused_but_stream_continues(self):
        """非内建实体是 XML 层合法拒收；后续封套不受影响。"""
        bad = (
            b'<envelope id="bad">'
            b'<a:record xmlns:a="urn:loan:alpha" id="X">'
            b'<a:title>&bogus;</a:title></a:record></envelope>')
        good = (
            b'<envelope id="good">'
            b'<b:record xmlns:b="urn:loan:beta" id="Y" kind="preview">'
            b'<b:title>ok</b:title></b:record></envelope>')
        for block in (1, 4, 8192):
            cp = Checkpoint(None)
            evs = []
            sp = StreamParser(
                {ALPHA: 5, BETA: 5}, cp, evs.append)
            for data in (bad, good):
                for i in range(0, len(data), block):
                    sp.feed(data[i:i + block])
            sp.close()
            kinds = [e.kind for e in evs]
            self.assertIn("parse-refused", kinds)
            self.assertIn("envelope-complete", kinds)
            self.assertTrue(
                any(getattr(e, "record_id", None) == "Y"
                    and e.kind == "preview" for e in evs))

    def test_unclosed_envelope_reports_truncation(self):
        trunc = (
            '<envelope id="t">'
            '<a:record xmlns:a="urn:loan:alpha" id="Z">'
            '<a:title>断').encode("utf-8")
        cp = Checkpoint(None)
        evs = []
        sp = StreamParser({ALPHA: 5}, cp, evs.append)
        for i in range(0, len(trunc), 1):
            sp.feed(trunc[i:i + 1])
        sp.close()
        self.assertTrue(any(e.kind == "envelope-truncated" for e in evs))
        # 已到达的标签仍然可见
        self.assertTrue(any(e.kind == "tag-visible" for e in evs))


class BenchmarkShapeTests(unittest.TestCase):
    def test_spec_dimensions(self):
        spec = BenchmarkSpec()
        envelopes = spec.build_envelopes()
        self.assertEqual(len(spec.libraries), 20)
        # 起始标签数（record + title + 每个封套的 envelope 标签），
        # 闭合标签含 '</' 不计入
        total_start_tags = 0
        max_text_chunk = 0
        for _env_id, blob in envelopes:
            total_start_tags += sum(
                1 for i in range(len(blob))
                if blob[i:i + 1] == b"<"
                and blob[i + 1:i + 2] != b"/")
            max_text_chunk = max(
                max_text_chunk,
                max((len(part) for part in blob.split(b"<")), default=0))
        self.assertAlmostEqual(total_start_tags, 18000, delta=400)
        # 长文字不超过 4096 B（留出标签本身的少量余量）
        self.assertLessEqual(max_text_chunk, 4096 + 64)


if __name__ == "__main__":
    unittest.main(verbosity=2)
