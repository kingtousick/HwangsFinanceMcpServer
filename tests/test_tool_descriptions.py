"""도구 설명 길이 제한 — 설명은 대화마다 컨텍스트에 실리므로 다시 불어나지 않게 막는다."""
import asyncio

import finance_server

MAX_DESC_CHARS = 300


def test_tool_descriptions_stay_short():
  tools = asyncio.run(finance_server.mcp.list_tools())
  too_long = {t.name: len(t.description or "") for t in tools
              if len(t.description or "") > MAX_DESC_CHARS}
  # 상세 설명은 docstring이 아니라 함수 안 # 주석에 둔다
  assert not too_long, f"설명이 {MAX_DESC_CHARS}자를 넘는 도구: {too_long}"
