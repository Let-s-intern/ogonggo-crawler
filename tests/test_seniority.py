"""제목만으로 팀장·시니어급이 분명한 공고 (2026-12-28 결정, `app/crawler/seniority.py`)."""

from __future__ import annotations

import pytest

from app.crawler.seniority import is_senior_title


@pytest.mark.parametrize(
    "title",
    [
        "시니어 백엔드 개발자",
        "[시니어] 퍼포먼스 마케터",
        "Senior SDV SW Connect Backend Engineer",
        "Sr. Product Manager",
        "Sr Software Engineer",
        "마케팅 팀장",
        "영업팀장 모집",
        "개발본부장",
        "인사 파트장(경력)",
        "백엔드 팀 리더",
        "테크 리드",
        "프론트엔드 리드",
        "Tech Lead",
        "Engineering Team Leader",
        "Head of Growth",
        "Principal Engineer",
        "수석연구원",
        "책임급 개발자",
        "리더급 기획자",
    ],
)
def test_팀장_시니어급이_분명한_제목(title: str) -> None:
    assert is_senior_title(title)


@pytest.mark.parametrize(
    "title",
    [
        # 잠재 고객을 뜻하는 lead
        "Lead Generation 마케터",
        "Marketing Lead Specialist",
        "B2B 리드 매니지먼트 담당자",
        "개발 리드 발굴 영업",
        "Tech Lead Generation Specialist",
        # 고령층을 뜻하는 시니어
        "시니어 케어 매니저",
        "시니어 사업 기획",
        "Senior Living Coordinator",
        # 신입·주니어도 뽑는다
        "백엔드 개발자 (주니어/시니어)",
        "Junior/Senior Designer",
        "차세대 팀 리더 신입 채용",
        # 그 사람을 뽑는 공고가 아니다
        "본부장 비서",
        "마케팅팀장기 계약직",
        "리더십 교육 운영 담당",
        "리더스코스메틱 영업 담당",
        # 회사 이름과 직무 이름. 애매해서 AI 가 가른다
        "SR 사무직 채용",
        "아트 디렉터",
        "상담실장",
        "백엔드 개발자",
        "",
    ],
)
def test_분명하지_않은_제목은_AI_에게_넘긴다(title: str) -> None:
    assert not is_senior_title(title)
