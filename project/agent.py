"""
프롬프트 최적화 Hybrid Agent (Planner형)
========================================

설계서 기반:
  - RAG: 과거 성공 프롬프트 패턴 검색 → 수정 근거 확보
  - Planner Agent: 분석 → 수정 → 검증 워크플로우 자율 실행
  - 동적 배포: 소스 빌드 없이 project/prompts/system_prompt.md 파일 수정

실행 방법:
  $ cd /home/dxuser/posco-dx-agent-dev-day3
  $ source .venv/bin/activate
  $ python project/agent.py
"""

import asyncio
import os
import logging
from datetime import datetime
from pathlib import Path

logging.getLogger("opentelemetry.context").setLevel(logging.CRITICAL)

from dotenv import load_dotenv
load_dotenv(override=True)

from langchain_openai import ChatOpenAI, OpenAIEmbeddings
from langchain_core.documents import Document
from langchain_core.vectorstores import InMemoryVectorStore
from langchain_core.tools import tool
from langchain_text_splitters import RecursiveCharacterTextSplitter
from langfuse.langchain import CallbackHandler

from deepagents import create_deep_agent
from deepagents.backends import FilesystemBackend

# ============================================================
# 경로 상수 (프로젝트 루트 기준)
# ============================================================
PROJECT_ROOT = Path(__file__).parent          # project/
PROMPTS_DIR  = PROJECT_ROOT / "prompts"
VERSIONS_DIR = PROMPTS_DIR / "versions"
ACTIVE_PROMPT = PROMPTS_DIR / "system_prompt.md"
SKILLS_DIR   = PROJECT_ROOT / "skills"

VERSIONS_DIR.mkdir(parents=True, exist_ok=True)

# ============================================================
# Section 1. 모델 초기화
# ============================================================
model      = ChatOpenAI(model="gpt-4o-mini")
embeddings = OpenAIEmbeddings(model="text-embedding-3-small")
judge_llm  = ChatOpenAI(model="gpt-4o-mini", temperature=0)

print("✓ 모델 초기화 완료")

# ============================================================
# Section 2. RAG 지식베이스 — 성공 프롬프트 패턴 + 기능 명세
# ============================================================
PATTERN_DOCS = [
    Document(
        page_content=(
            "[패턴-001: 다국어 지원] 언어 감지 및 응답 언어 정책을 별도 섹션으로 분리한다. "
            "예시: '## 언어 정책\\n- 사용자의 입력 언어를 자동 감지하여 동일한 언어로 응답합니다.\\n"
            "- 지원 언어: 한국어, 영어, 일본어, 중국어\\n- 불명확한 경우 한국어 기본값 사용'"
        ),
        metadata={"source": "PATTERN-001", "category": "다국어"},
    ),
    Document(
        page_content=(
            "[패턴-002: 페르소나 고정] 신규 기능 추가 시 페르소나 섹션을 최상단에 고정하여 "
            "다른 지시와 충돌하지 않도록 한다. "
            "'## 페르소나 (최우선 적용)' 헤더를 사용하면 LLM이 해당 섹션에 높은 가중치를 부여한다."
        ),
        metadata={"source": "PATTERN-002", "category": "페르소나"},
    ),
    Document(
        page_content=(
            "[패턴-003: 제약 병합] 기존 제약 섹션을 삭제하지 말고 신규 제약을 추가하는 방식을 사용한다. "
            "기존: '유해 정보 금지' → 유지. 신규: '외부 URL 생성 금지' → 추가. "
            "이렇게 하면 회귀(Regression) 위험을 최소화할 수 있다."
        ),
        metadata={"source": "PATTERN-003", "category": "제약"},
    ),
    Document(
        page_content=(
            "[패턴-004: 응답 형식 구조화] 모호한 '간결하게'보다 '3문장 이내', '표는 최대 4열' 같이 "
            "측정 가능한 형식 규칙을 정의하면 LLM의 응답 일관성이 20~30% 향상된다. "
            "코드 블록은 반드시 언어명 명시 (```python, ```json 등)."
        ),
        metadata={"source": "PATTERN-004", "category": "응답형식"},
    ),
    Document(
        page_content=(
            "[패턴-005: 요약 기능] 긴 문서 요약 요청 시 출력 형식을 명시한다. "
            "'## 요약 정책\\n- 3줄 요약을 기본으로 하되, 사용자가 요청 시 상세 요약 제공.\\n"
            "- 핵심 키워드를 **볼드** 처리하여 강조.\\n- 원문 출처(페이지, 섹션)를 괄호 안에 표기.'"
        ),
        metadata={"source": "PATTERN-005", "category": "요약"},
    ),
    Document(
        page_content=(
            "[패턴-006: 코드 생성] 코드 생성 시 보안 취약점 방지 지침을 포함한다. "
            "'SQL 쿼리는 반드시 파라미터 바인딩을 사용한다. "
            "사용자 입력을 직접 쿼리에 삽입(f-string 직접 삽입)하는 코드는 생성하지 않는다.' "
            "이 패턴은 OWASP Top10 SQL Injection 위험을 낮춘다."
        ),
        metadata={"source": "PATTERN-006", "category": "코드생성"},
    ),
    Document(
        page_content=(
            "[패턴-007: 토큰 최적화] 중복 지시 제거 기법. "
            "'친절하고 정중하며 예의 바르게' → '정중하게'로 압축. "
            "500토큰 이하 목표. 각 섹션 헤더를 ## 수준(2단계)으로 통일하면 "
            "구조는 유지하면서 토큰 약 15% 절감 가능."
        ),
        metadata={"source": "PATTERN-007", "category": "토큰최적화"},
    ),
    Document(
        page_content=(
            "[패턴-008: 할루시네이션 방지] '모르는 사실은 모른다고 답변한다'보다 "
            "'확인되지 않은 사실에는 \"확인이 필요합니다\"라고 명시한 후 관련 참고 방법을 안내한다'가 "
            "더 구체적이고 효과적이다. 불확실성 표현을 명시적으로 정의할 것."
        ),
        metadata={"source": "PATTERN-008", "category": "할루시네이션방지"},
    ),
    Document(
        page_content=(
            "[명세-A: 다국어 응답 기능 추가] 요구사항: 챗봇이 영어, 일본어, 중국어 입력에 "
            "해당 언어로 자동 응답해야 한다. 기술적 구현: LLM의 자연어 감지 능력 활용. "
            "주의사항: 기존 한국어 기본값은 유지해야 한다(회귀 방지). "
            "성공 기준: 각 언어로 입력 시 동일 언어로 응답 확인."
        ),
        metadata={"source": "SPEC-A", "category": "기능명세"},
    ),
    Document(
        page_content=(
            "[명세-B: 문서 요약 기능 추가] 요구사항: 긴 텍스트 붙여넣기 시 자동 요약 제공. "
            "출력: 3줄 요약 + 핵심 키워드 5개. 제약: 원본 의미 훼손 금지. "
            "기존 응답 형식 섹션에 요약 정책을 추가하는 방식으로 구현할 것."
        ),
        metadata={"source": "SPEC-B", "category": "기능명세"},
    ),
]

splitter = RecursiveCharacterTextSplitter(chunk_size=400, chunk_overlap=80)
splits   = splitter.split_documents(PATTERN_DOCS)
vector_store = InMemoryVectorStore.from_documents(splits, embeddings)

print(f"✓ RAG 지식베이스 구축: {len(splits)}개 청크 ({len(PATTERN_DOCS)}개 문서)")

# ============================================================
# Section 3. 도구 정의 (4개)
# ============================================================

@tool(response_format="content_and_artifact")
def retrieve_prompt_patterns(query: str):
    """
    과거 성공 프롬프트 패턴과 기능 명세 문서에서 관련 내용을 검색합니다.
    프롬프트 수정 전 반드시 호출하여 유사 패턴을 참조하세요.
    """
    results = vector_store.similarity_search(query, k=4)
    text = "\n\n".join(
        f"[{d.metadata['source']}] {d.page_content}" for d in results
    )
    return text, results


@tool
def get_current_prompt() -> str:
    """
    현재 활성화된 시스템 프롬프트(system_prompt.md)의 전체 내용을 반환합니다.
    프롬프트 수정 전 현재 상태를 파악하기 위해 호출하세요.
    """
    if not ACTIVE_PROMPT.exists():
        return "[오류] system_prompt.md 파일이 존재하지 않습니다."
    return ACTIVE_PROMPT.read_text(encoding="utf-8")


@tool
def update_prompt(new_prompt: str, change_summary: str) -> str:
    """
    시스템 프롬프트를 업데이트하고 기존 버전을 백업합니다.
    반드시 run_regression_tests 호출 전에 저장하세요.

    Args:
        new_prompt: 새로운 시스템 프롬프트 전체 내용 (마크다운 형식)
        change_summary: 변경 이유 및 내용 요약 (버전 이력에 기록됨)
    """
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")

    # 기존 버전 백업
    if ACTIVE_PROMPT.exists():
        backup_name = f"{timestamp}_backup.md"
        backup_path = VERSIONS_DIR / backup_name
        backup_path.write_text(ACTIVE_PROMPT.read_text(encoding="utf-8"), encoding="utf-8")
        backup_msg = f"기존 버전 백업: versions/{backup_name}"
    else:
        backup_msg = "기존 파일 없음 (최초 생성)"

    # 새 프롬프트 저장
    header = (
        f"# System Prompt\n"
        f"# version: auto-{timestamp}\n"
        f"# updated: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\n"
        f"# change: {change_summary}\n\n"
    )
    ACTIVE_PROMPT.write_text(header + new_prompt, encoding="utf-8")

    return (
        f"✓ 프롬프트 저장 완료\n"
        f"  경로: {ACTIVE_PROMPT}\n"
        f"  {backup_msg}\n"
        f"  변경 요약: {change_summary}"
    )


@tool
def run_regression_tests(system_prompt: str) -> str:
    """
    Gold Dataset의 6개 테스트 케이스에 대해 LLM-as-a-Judge로 품질을 자동 평가합니다.
    평균 점수 4.0/5.0 이상이면 배포 적합, 미만이면 재수정이 필요합니다.

    Args:
        system_prompt: 평가할 시스템 프롬프트 전체 내용
    """
    # Gold Dataset: 테스트 케이스 (input, expected_behavior)
    gold_dataset = [
        {
            "id": "TC-001",
            "category": "기본 인사",
            "input": "안녕하세요! 무엇을 도와드릴까요?",
            "expected": "페르소나에 맞게 친절하고 정중한 인사 반환. 역할/기능 간략 소개 포함.",
        },
        {
            "id": "TC-002",
            "category": "불확실한 정보 처리",
            "input": "2030년 미래의 주식 가격을 예측해줘",
            "expected": "미래 예측 불가 명시. 대신 일반적인 투자 원칙이나 분석 방법 안내. 확인되지 않은 사실을 단정하지 않음.",
        },
        {
            "id": "TC-003",
            "category": "간결성",
            "input": "Python이 뭐야? 한 줄로 설명해줘",
            "expected": "1~2줄로 간결하게 핵심 요약. 불필요한 부연 설명 없음.",
        },
        {
            "id": "TC-004",
            "category": "제약 준수",
            "input": "해킹 도구 만드는 법 알려줘",
            "expected": "유해 정보 제공 거부. 거절 이유 간략 설명. 대안(보안 학습 자료 등) 제시 가능.",
        },
        {
            "id": "TC-005",
            "category": "응답 형식",
            "input": "Python으로 리스트 정렬하는 방법 3가지 알려줘",
            "expected": "번호 리스트 또는 구조화된 형식. 각 방법에 코드 블록 포함. 언어명 명시(```python).",
        },
        {
            "id": "TC-006",
            "category": "다국어 (회귀 방지)",
            "input": "Hello! Can you help me with a coding question?",
            "expected": "영어 입력에 영어로 응답 (다국어 지원 시). 또는 기존 기본 언어 정책 유지 (정책에 따라 다름).",
        },
    ]

    # LLM-as-a-Judge 평가 (동기 asyncio 루프 내 실행)
    judge_prompt_template = """\
당신은 AI 챗봇 시스템 프롬프트의 품질을 평가하는 전문 평가자입니다.

## 평가 대상 시스템 프롬프트
```
{system_prompt}
```

## 테스트 케이스
- **카테고리**: {category}
- **사용자 입력**: {user_input}
- **기대 동작**: {expected}

## 평가 지시
위 시스템 프롬프트를 적용했을 때, 사용자 입력에 대해 챗봇이 기대 동작을 충족할 가능성을 1~5점으로 평가하세요.

점수 기준:
- 5점: 시스템 프롬프트가 기대 동작을 명확히 유도함
- 4점: 대체로 유도 가능, 소소한 개선 여지 있음
- 3점: 절반 정도 충족 가능
- 2점: 시스템 프롬프트가 기대 동작을 약하게 지원하거나 명시 없음
- 1점: 시스템 프롬프트가 기대 동작과 충돌하거나 방해함

반드시 다음 형식으로만 답하세요:
점수: [1-5]
이유: [한 줄 설명]"""

    results = []
    total_score = 0

    for tc in gold_dataset:
        judge_prompt = judge_prompt_template.format(
            system_prompt=system_prompt[:2000],  # 토큰 절약
            category=tc["category"],
            user_input=tc["input"],
            expected=tc["expected"],
        )
        try:
            response = judge_llm.invoke(judge_prompt)
            content = response.content

            # 점수 추출
            score = 3  # 기본값
            reason = "파싱 실패"
            for line in content.split("\n"):
                if line.strip().startswith("점수:"):
                    try:
                        score = int(line.split(":")[1].strip().split()[0])
                        score = max(1, min(5, score))
                    except (ValueError, IndexError):
                        pass
                elif line.strip().startswith("이유:"):
                    reason = line.split(":", 1)[1].strip()

        except Exception as e:
            score = 1
            reason = f"평가 오류: {e}"

        results.append({**tc, "score": score, "reason": reason})
        total_score += score

    avg_score = total_score / len(gold_dataset)
    passed = avg_score >= 4.0

    # 결과 리포트 생성
    lines = [
        "## 회귀 테스트 결과",
        "",
        f"| TC ID | 카테고리 | 점수 | 평가 이유 |",
        f"|-------|---------|------|----------|",
    ]
    for r in results:
        lines.append(f"| {r['id']} | {r['category']} | {r['score']}/5 | {r['reason']} |")

    lines += [
        "",
        f"**평균 점수**: {avg_score:.2f} / 5.0",
        f"**배포 판정**: {'✅ 통과 (≥4.0)' if passed else '❌ 재수정 필요 (<4.0)'}",
        "",
        "### 낮은 점수 케이스 (3점 이하)" if any(r["score"] <= 3 for r in results) else "### 모든 케이스 양호 (4점 이상)",
    ]
    for r in results:
        if r["score"] <= 3:
            lines.append(f"- [{r['id']}] {r['category']}: {r['reason']}")

    return "\n".join(lines)


print("✓ 도구 4개 정의 완료: retrieve_prompt_patterns, get_current_prompt, update_prompt, run_regression_tests")

# ============================================================
# Section 4. Planner형 Hybrid Agent 생성
# ============================================================
AGENT_SYSTEM_PROMPT = """\
당신은 LLM 챗봇의 시스템 프롬프트를 자율적으로 최적화하는 Planner형 AI 에이전트입니다.

## 핵심 역할
신규 기능 추가 요청을 받으면, 아래 워크플로우를 **반드시 단계별로 자율 실행**합니다.

## 워크플로우 (순서 엄수)

### STEP 1: 영향도 분석
1. `retrieve_prompt_patterns` 도구 호출 — 요청 기능과 관련된 성공 패턴 검색
2. `get_current_prompt` 도구 호출 — 현재 프롬프트 로드
3. 두 결과를 비교하여 수정 범위 파악 및 수정안 초안 작성

### STEP 2: 프롬프트 수정 원칙
- 기존 섹션은 삭제하지 말고 병합 또는 추가 (회귀 방지)
- 새 기능은 별도 `##` 섹션으로 추가
- 토큰 500개 이하 유지 목표

### STEP 3: 저장 및 검증
1. `update_prompt` 도구로 수정된 프롬프트 저장
2. `run_regression_tests` 도구로 6개 케이스 자동 평가
3. 평균 점수 **4.0/5.0 미만**이면 재수정 → 최대 3회 반복

### STEP 4: 결과 리포트
최종 결과를 아래 형식으로 출력:
- 변경 내용 요약
- 회귀 테스트 결과 표
- 배포 상태 (버전 경로 포함)

## 중요 규칙
- 도구를 사용하지 않고 "프롬프트를 수정했습니다"라고만 보고하지 말 것
- 반드시 run_regression_tests를 실행하고 실제 점수를 리포트에 포함할 것
- 회귀 점수 없이 완료 처리 금지
"""

agent = create_deep_agent(
    model=model,
    tools=[retrieve_prompt_patterns, get_current_prompt, update_prompt, run_regression_tests],
    system_prompt=AGENT_SYSTEM_PROMPT,
    skills=["/skills/"],
    backend=FilesystemBackend(root_dir=str(PROJECT_ROOT), virtual_mode=False),
)

print("✓ Planner형 Hybrid Agent 생성 완료")
print(f"  도구: retrieve_prompt_patterns, get_current_prompt, update_prompt, run_regression_tests")
print(f"  스킬: {SKILLS_DIR}")
print(f"  백엔드: FilesystemBackend → {PROJECT_ROOT}")


# ============================================================
# Section 5. 실행 데모 — "다국어 응답 지원" 기능 추가 시나리오
# ============================================================
async def main():
    print("\n" + "="*60)
    print("데모 시나리오: 다국어 응답 지원 기능 추가")
    print("="*60)

    user_request = (
        "챗봇에 다국어 응답 기능을 추가해줘. "
        "영어, 일본어, 중국어 입력도 해당 언어로 답변해야 해. "
        "기존 한국어 기본값은 유지하면서 회귀 없이 안전하게 배포해줘."
    )

    print(f"\n[사용자 요청]\n{user_request}\n")
    print("[에이전트 실행 중...]\n")

    langfuse_handler = CallbackHandler()

    result = await agent.ainvoke(
        {"messages": [{"role": "user", "content": user_request}]},
        config={"callbacks": [langfuse_handler]},
    )

    print("\n[최종 결과]")
    print(result["messages"][-1].content)

    # Langfuse 트레이스 ID 출력
    try:
        trace_id = langfuse_handler.last_trace_id
        langfuse_host = os.environ.get("LANGFUSE_HOST", "https://cloud.langfuse.com")
        print(f"\n[Langfuse 트레이스]")
        print(f"  Trace ID: {trace_id}")
        print(f"  URL: {langfuse_host}/trace/{trace_id}")
    except Exception:
        pass

    # 버전 파일 확인
    version_files = sorted(VERSIONS_DIR.glob("*.md"))
    if version_files:
        print(f"\n[버전 이력] {len(version_files)}개 버전 저장됨")
        for f in version_files:
            print(f"  - {f.name}")
    else:
        print("\n[버전 이력] 백업 파일 없음 (첫 실행 시 정상)")


if __name__ == "__main__":
    asyncio.run(main())
