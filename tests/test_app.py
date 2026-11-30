import json
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "backend", "chat"))
os.environ.setdefault("AWS_DEFAULT_REGION", "ap-northeast-2")

import app  # noqa: E402

SECRET = "test-secret-1234567890"


def event(path, method, body=None, secret=SECRET):
    headers = {"X-Origin-Verify": secret} if secret else {}
    return {"path": path, "httpMethod": method, "headers": headers,
            "body": json.dumps(body, ensure_ascii=False) if body is not None else None}


def kb_hit(title, article, text, score, stages="계약"):
    return {"content": {"text": f"{title} > {article} (제목)\n시행 2026-01-02 (현행)\n\n{text}"},
            "score": score,
            "metadata": {"title": title, "article": article, "articleTitle": "제목",
                         "effectiveDate": "2026-01-02", "stages": stages, "url": "https://law.go.kr/x"}}


def converse_reply(text):
    return {"output": {"message": {"content": [{"text": text}]}}}


@mock.patch.dict(os.environ, {"ORIGIN_VERIFY_SECRET": SECRET, "TABLE_NAME": "t",
                              "KNOWLEDGE_BASE_ID": "KB1", "MODEL_ID": "m"})
class HandlerTest(unittest.TestCase):
    def test_mask_pii(self):
        text = "제 번호는 010-1234-5678, 주민번호 990101-1234567, 계좌 110-123-456789 입니다"
        masked, found = app.mask_pii(text)
        self.assertNotIn("5678", masked)
        self.assertNotIn("1234567", masked)
        self.assertNotIn("456789", masked)
        self.assertEqual(found, ["[주민등록번호]", "[전화번호]", "[계좌번호]"])

    def test_mask_pii_followed_by_korean(self):
        masked, found = app.mask_pii("집주인 번호는 010-1234-5678이에요")
        self.assertEqual(masked, "집주인 번호는 [전화번호]이에요")

    def test_mask_pii_keeps_dates(self):
        masked, found = app.mask_pii("2026-11-20에 계약했어요")
        self.assertEqual(found, [])

    def test_rejects_without_cloudfront_header(self):
        res = app.handler(event("/api/health", "GET", secret=None), None)
        self.assertEqual(res["statusCode"], 403)

    def test_health(self):
        res = app.handler(event("/api/health", "GET"), None)
        self.assertEqual(res["statusCode"], 200)
        self.assertEqual(json.loads(res["body"])["status"], "ok")

    def _chat(self, body, hits, reply="결론입니다 [1]."):
        table, agent, br = mock.Mock(), mock.Mock(), mock.Mock()
        agent.retrieve.return_value = {"retrievalResults": hits}
        br.converse.return_value = converse_reply(reply)
        with mock.patch.object(app, "_get_table", return_value=table), \
             mock.patch.object(app, "_get_agent_rt", return_value=agent), \
             mock.patch.object(app, "_get_bedrock_rt", return_value=br):
            res = app.handler(event("/api/chat", "POST", body), None)
        return res, json.loads(res["body"]), table, agent, br

    def test_chat_rag_flow(self):
        hits = [kb_hit("주택임대차보호법", "제3조의3", "임차권등기명령을 신청할 수 있다.", 0.6, "퇴거"),
                kb_hit("민법", "제623조", "수선의무", 0.4)]
        res, data, table, agent, br = self._chat(
            {"message": "보증금 안 돌려줘요 010-1111-2222", "stage": "퇴거"}, hits,
            reply="임차권등기명령을 신청할 수 있어요 [1][7].")
        self.assertEqual(res["statusCode"], 200)
        # 개인정보는 검색·생성·저장 어디에도 가지 않는다
        q = agent.retrieve.call_args.kwargs["retrievalQuery"]["text"]
        self.assertNotIn("1111", q)
        self.assertIn("임차권등기명령", q)  # 구어체 → 법령 용어 보완
        self.assertNotIn("1111", json.dumps(br.converse.call_args.kwargs, ensure_ascii=False))
        stored = table.put_item.call_args.kwargs["Item"]
        self.assertIn("[전화번호]", stored["message"])
        self.assertEqual(stored["expiresAt"] - stored["createdAt"], 30 * 86400)
        # 없는 근거 번호 [7]은 지우고, 쓰인 근거만 cited
        self.assertEqual(data["answer"], "임차권등기명령을 신청할 수 있어요 [1].")
        self.assertEqual([s["cited"] for s in data["sources"]], [True, False])
        self.assertEqual(data["sources"][0]["article"], "제3조의3")
        self.assertNotIn("시행 2026-01-02", data["sources"][0]["excerpt"])
        self.assertIn("132", data["disclaimer"])

    def test_chat_no_evidence_when_scores_low(self):
        res, data, _, _, br = self._chat({"message": "맛집 추천해줘"}, [kb_hit("민법", "제618조", "x", 0.1)])
        self.assertTrue(data["noEvidence"])
        self.assertEqual(data["sources"], [])
        br.converse.assert_not_called()

    def test_chat_no_evidence_from_model(self):
        _, data, _, _, _ = self._chat({"message": "주식 투자"}, [kb_hit("민법", "제618조", "x", 0.5)],
                                      reply="NO_EVIDENCE")
        self.assertTrue(data["noEvidence"])
        self.assertIn("근거를 찾지 못했습니다", data["answer"])

    def test_stage_bonus_reorders(self):
        hits = [kb_hit("A", "제1조", "a", 0.50, "계약"), kb_hit("B", "제2조", "b", 0.49, "퇴거")]
        _, data, _, _, _ = self._chat({"message": "질문", "stage": "퇴거"}, hits)
        self.assertEqual(data["sources"][0]["title"], "B")

    def test_bedrock_error_returns_502_with_disclaimer(self):
        agent = mock.Mock()
        agent.retrieve.side_effect = RuntimeError("boom")
        with mock.patch.object(app, "_get_agent_rt", return_value=agent):
            res = app.handler(event("/api/chat", "POST", {"message": "질문"}), None)
        self.assertEqual(res["statusCode"], 502)
        self.assertIn("132", json.loads(res["body"])["disclaimer"])

    def test_partial_answer_with_no_evidence_token(self):
        # 버그 재현: 근거 없는 일부 답변 + 끝에 NO_EVIDENCE → 토큰이 화면에 그대로 노출됐었음
        _, data, _, _, _ = self._chat({"message": "q"}, [kb_hit("A", "제1조", "x", 0.5)],
                                      reply="자료에 기한이 없습니다.\n\nNO_EVIDENCE")
        self.assertTrue(data["noEvidence"])
        self.assertNotIn("NO_EVIDENCE", data["answer"])

    def test_markdown_removed(self):
        _, data, _, _, _ = self._chat({"message": "q"}, [kb_hit("A", "제1조", "x", 0.5)],
                                      reply="**결론** 입니다 [1]\n\n---\n## 이유\n- 항목 [1]")
        self.assertNotIn("**", data["answer"])
        self.assertNotIn("---", data["answer"])
        self.assertNotIn("#", data["answer"])

    def test_one_law_cannot_take_all_slots(self):
        hits = [kb_hit("규칙", f"제{i}조", "x", 0.73 - i * 0.001) for i in range(5)] + \
               [kb_hit("주택임대차보호법", "제3조", "대항력", 0.70)]
        _, data, _, _, _ = self._chat({"message": "q"}, hits)
        titles = [s["title"] for s in data["sources"]]
        self.assertEqual(titles.count("규칙"), 2)
        self.assertIn("주택임대차보호법", titles)

    def test_term_query_brings_core_article(self):
        # 버그 재현: 전체 질문 검색에는 제3조의3이 없고, 용어 검색에만 있음 → 합쳐서 근거에 들어가야 함
        full = [kb_hit("주택임대차보호법", "제3조의2", "회수", 0.69, "퇴거"),
                kb_hit("민법", "제646조", "x", 0.65)]
        term = [kb_hit("주택임대차보호법", "제3조의3", "임차권등기명령", 0.69, "퇴거")]
        term[0]["metadata"]["articleTitle"] = "임차권등기명령"
        table, agent, br = mock.Mock(), mock.Mock(), mock.Mock()
        agent.retrieve.side_effect = [{"retrievalResults": full}, {"retrievalResults": term}]
        br.converse.return_value = converse_reply("임차권등기명령 [1]")
        with mock.patch.object(app, "_get_table", return_value=table), \
             mock.patch.object(app, "_get_agent_rt", return_value=agent), \
             mock.patch.object(app, "_get_bedrock_rt", return_value=br):
            res = app.handler(event("/api/chat", "POST", {
                "message": "집주인이 보증금을 안 돌려줘요", "stage": "퇴거"}), None)
        data = json.loads(res["body"])
        self.assertEqual(agent.retrieve.call_count, 2)
        self.assertIn("임차권등기명령", agent.retrieve.call_args_list[1].kwargs["retrievalQuery"]["text"])
        self.assertEqual(data["sources"][0]["article"], "제3조의3")  # 제목 가산점으로 1순위

    def test_generic_terms_get_no_title_bonus(self):
        # 버그 재현: '전입신고랑 … 해야'가 신고 패턴에 걸려 '주택·임대차·신고' 같은 일반어로 가산점이 퍼졌음
        self.assertNotIn("신고", [t for t in app.legal_terms("전입신고랑 확정일자는 언제까지 해야 해요?")
                                  if t == "신고"])
        self.assertNotIn("주택 임대차 계약의 신고",
                         " ".join(app.legal_terms("전입신고랑 확정일자는 언제까지 해야 해요?")))

    def test_broken_furniture_maps_to_repair_terms(self):
        # 버그 재현: '침대가 부러졌어 … 사야해?'에 법령 용어가 붙지 않아 엉뚱한 조문만 검색 → 근거 없음
        for q in ["월세로 지금 거주 하고 있는데 침대가 부러졌어 이거 내가 사야해?",
                  "옵션 에어컨이 망가졌는데 집주인이 바꿔줘야 해?",
                  "세탁기 안돼요 교체해 달라고 해도 돼요?"]:
            self.assertIn("수선의무", app.legal_terms(q), q)
        self.assertNotIn("수선의무", app.legal_terms("방이 깨끗한지 어떻게 확인해요?"))

    def test_check_citations(self):
        text, used = app.check_citations("a [2] b [1, 9] c [3]", 3)
        self.assertEqual(text, "a [2] b [1] c [3]")
        self.assertEqual(used, [1, 2, 3])

    def test_chat_validation(self):
        res = app.handler(event("/api/chat", "POST", {"message": ""}), None)
        self.assertEqual(res["statusCode"], 400)
        res = app.handler(event("/api/chat", "POST", {"message": "hi", "stage": "없음"}), None)
        self.assertEqual(res["statusCode"], 400)


if __name__ == "__main__":
    unittest.main()
