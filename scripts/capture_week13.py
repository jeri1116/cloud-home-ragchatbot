"""13주차 보고서용 실행 화면을 캡처한다 (시스템 Chrome + Playwright).

사용: .venv/bin/python scripts/capture_week13.py <CloudFront URL>
결과: docs/screenshots/week13/*.png
"""

import pathlib
import sys

from playwright.sync_api import sync_playwright

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from capture_screens import term_html  # noqa: E402

ROOT = pathlib.Path(__file__).resolve().parent.parent
EVID = ROOT / "docs" / "evidence" / "week13"
OUT = ROOT / "docs" / "screenshots" / "week13"
OUT.mkdir(parents=True, exist_ok=True)

QUESTIONS = [
    ("11_q_moving_in.png", "입주", "이사하고 전입신고랑 확정일자는 언제까지 해야 보증금을 지킬 수 있어요?"),
    ("12_q_deposit.png", "퇴거", "계약이 끝났는데 집주인이 보증금을 안 돌려줘요. 집주인 번호는 010-1234-5678이에요. 어떻게 해야 하나요?"),
    ("13_q_repair.png", "거주", "살다가 보일러가 고장났는데 수리비는 누가 내야 해요?"),
    ("14_q_report.png", "계약", "월세 계약하면 전월세 신고를 꼭 해야 하나요?"),
    ("15_q_special_terms.png", "계약", "2년 안 채우고 나가면 위약금 내라는 특약을 넣자는데 괜찮나요?"),
    ("16_q_no_evidence.png", "계약", "근처 맛집 추천해줘"),
    ("18_q_bed.png", "거주", "월세로 지금 거주 하고 있는데 침대가 부러졌어 이거 내가 사야해?"),  # 디버깅 10
]


def fit_and_shoot(page, path):
    """내용 전체 높이에 맞춘 창으로 찍는다 (fixed 입력창이 본문을 가리지 않게)."""
    h = page.evaluate("document.documentElement.scrollHeight")
    page.set_viewport_size({"width": 1100, "height": max(h, 700)})
    page.wait_for_timeout(400)
    page.screenshot(path=str(path))


def ask(browser, site, stage, question, mobile=False):
    vp = {"width": 390, "height": 844} if mobile else {"width": 1100, "height": 900}
    page = browser.new_page(viewport=vp, device_scale_factor=2)
    page.goto(site, wait_until="networkidle")
    page.wait_for_selector(".dot.ok", timeout=15000)
    page.select_option("#stage", stage)
    page.fill("#message", question)
    page.click("#send")
    page.wait_for_selector(".msg:not(.user) .bot:not(.loading)", timeout=60000)
    cites = page.locator(".cite")
    if cites.count():
        cites.first.click()  # 근거 번호를 눌러 출처 카드(원문)를 펼친 상태로 찍는다
        page.wait_for_timeout(800)
    page.evaluate("window.scrollTo(0, 0)")
    return page


def main(site: str) -> None:
    with sync_playwright() as p:
        browser = p.chromium.launch(channel="chrome")

        # 10) 첫 화면
        page = browser.new_page(viewport={"width": 1100, "height": 760}, device_scale_factor=2)
        page.goto(site, wait_until="networkidle")
        page.wait_for_selector(".dot.ok", timeout=15000)
        page.screenshot(path=str(OUT / "10_web_home.png"))
        page.close()

        # 11~16) 대표 질문
        for name, stage, q in QUESTIONS:
            page = ask(browser, site, stage, q)
            fit_and_shoot(page, OUT / name)
            page.close()
            print("captured", name)

        # 17) 휴대폰 화면
        page = ask(browser, site, "퇴거", QUESTIONS[1][2], mobile=True)
        page.screenshot(path=str(OUT / "17_mobile.png"), full_page=False)
        page.close()

        # 20~) 터미널 확인 결과
        for name, title, src in [
            ("20_kb_ingestion.png", "문서 준비 → S3 processed/ → Knowledge Bases 동기화", "kb.txt"),
            ("21_tests.png", "단위 테스트 18개 · 템플릿 검사", "tests.txt"),
            ("22_error_usecase_form.png", "CloudWatch Logs — 오류 1: Claude 사용 신청서 미제출 (HTTP 502)", "error_usecase_form.txt"),
        ]:
            doc = term_html(title, (EVID / src).read_text())
            probe = browser.new_page(viewport={"width": 1100, "height": 300})
            probe.set_content(doc)
            height = probe.evaluate("document.documentElement.scrollHeight")
            probe.close()
            shot = browser.new_page(viewport={"width": 1100, "height": height}, device_scale_factor=2)
            shot.set_content(doc)
            shot.wait_for_timeout(300)
            shot.screenshot(path=str(OUT / name))
            shot.close()
        browser.close()


if __name__ == "__main__":
    main(sys.argv[1])
