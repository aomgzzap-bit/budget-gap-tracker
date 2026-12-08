"""Claude API 연결 확인: .env 의 키로 모델 목록을 조회한다 (토큰 사용 없음, 무료).

실행: python src/check_api.py
키 값은 출력하지 않는다.
"""

from pathlib import Path

import anthropic
from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parents[1]
load_dotenv(ROOT / ".env", override=True)

import os  # noqa: E402

if not os.environ.get("ANTHROPIC_API_KEY", "").strip():
    raise SystemExit(".env 의 ANTHROPIC_API_KEY= 뒤가 비어 있습니다. 키를 붙여 넣고 저장한 뒤 다시 실행하세요.")

try:
    client = anthropic.Anthropic()
    ids = [m.id for m in client.models.list(limit=50)]
    target = "claude-opus-5-5"
    print(f"연결 성공: 모델 {len(ids)}개 조회, {target} {'사용 가능' if target in ids else '목록에 없음'}")
except anthropic.AuthenticationError:
    print("인증 실패: .env 의 ANTHROPIC_API_KEY 값을 확인하세요 (앞뒤 공백·따옴표 없이).")
except anthropic.PermissionDeniedError:
    print("권한 없음: 키의 워크스페이스 권한을 확인하세요.")
except anthropic.APIConnectionError:
    print("네트워크 오류: 인터넷 연결을 확인하세요.")
except Exception as e:  # noqa: BLE001
    print(f"오류: {type(e).__name__}: {e}")
