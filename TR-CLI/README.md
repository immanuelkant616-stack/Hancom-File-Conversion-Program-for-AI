# TR CLI / MCP

TR의 문서 편집 엔진을 터미널과 AI의 로컬 MCP 도구에서 쓰는 별도 프로그램입니다. 원본에서 문단 표지와 서식 정보가 포함된 `원고.md`를 만들고, AI가 돌려준 Markdown이나 편집 명령을 적용해 새 문서를 저장합니다. 기존 TR 프로젝트와 같은 원고 문법을 씁니다. [TR 문서](https://github.com/immanuelkant616-stack/Hancom-File-Conversion-Program-for-AI)

## 실행하기

압축을 푼 폴더에서 PowerShell을 열고 실행합니다. Python 3.11 이상이 필요합니다. `tr.cmd`는 Windows용이며 `python tr.py`로도 같은 명령을 실행할 수 있습니다.

```powershell
.\tr.cmd --help
.\tr.cmd doctor
```

HWP·HWPX를 열고 저장할 때는 Windows의 데스크톱 한글을 사용합니다. `doctor --probe`는 실제로 한글에서 빈 문서를 읽어 연결 상태를 검사합니다. HML은 한글 문서의 XML 형식으로, `export`와 `apply`에서 Python으로 직접 읽고 쓸 수 있습니다. 한글에서 `.hml`로 내보낸 뒤 교정하거나 `.hml` 결과를 한글에서 열어 `.hwp`로 저장할 수 있습니다.

PDF로 시작할 때는 `py -3 -m pip install pymupdf`로 PyMuPDF를 준비합니다. TR이 PDF의 텍스트와 배치를 바탕으로 HWP를 다시 구성하고 그 파일에서 원고를 만듭니다. 스캔본은 Windows 한국어 OCR을 사용합니다. PDF 변환본의 줄바꿈과 쪽 배치는 원본 PDF와 달라질 수 있습니다.

## CLI로 문제지 고치기

```powershell
.\tr.cmd export "C:\TR작업\문제지.hwp" --workspace "C:\TR작업"
.\tr.cmd plan 문제지_TR 수정본.md --workspace "C:\TR작업"
.\tr.cmd apply 문제지_TR 수정본.md -o 문제지_교정.hwp --workspace "C:\TR작업"
```

첫 명령은 `문제지_TR` 안에 `원고.md`를 만듭니다. 그 파일을 AI에게 주면서 “3번 문항에서 ‘적절하지 않은’에 원본의 밑줄 스타일을 적용하고, 같은 문구에 확인 의견을 메모로 달아 줘”처럼 요청하세요. AI가 돌려준 파일을 `수정본.md`로 작업 폴더에 두면 두 번째와 세 번째 명령으로 검사하고 저장할 수 있습니다. `apply`는 기본적으로 명령 하나라도 실패하면 저장을 중단합니다. 성공한 명령만 저장하려면 `--allow-partial`을 지정하세요.

| 명령 | 기능 |
| --- | --- |
| `export 원본 [다른 원본 …]` | 원본별 프로젝트와 AI용 원고를 만듭니다. 기본 폴더 이름은 `원본이름_TR`입니다. |
| `inspect 프로젝트` | 프로젝트와 생성한 파일의 경로를 보여 줍니다. |
| `read 프로젝트 --part guide` | 원고 또는 자료를 표준 출력으로 보냅니다. `part`는 `manuscript`, `guide`, `text`, `profile` 중에서 선택합니다. |
| `plan 프로젝트 수정본` | 적용 가능한 명령 수와 실패 이유를 확인합니다. 이 단계는 저장 전 문서 데이터를 기준으로 검토합니다. |
| `apply 프로젝트 수정본` | 기존 파일과 별도로 편집본을 저장합니다. `-o`를 생략하면 프로젝트 폴더에 `편집본`을 만듭니다. |

`--workspace`를 생략하면 현재 폴더를 기준으로 상대 경로를 읽고 씁니다. `plan`과 `apply`에는 TR 편집 JSON도 넘길 수 있습니다. 수정 파일명 대신 `-`를 쓰면 UTF-8 Markdown 또는 JSON을 표준 입력에서 받습니다. 자동화 스크립트에서는 `--json`으로 경로와 실패 내역을 받을 수 있습니다. 일부 편집만 저장한 `apply --allow-partial`은 종료 코드 2를 반환합니다.

## AI에 MCP로 연결하기

```powershell
.\tr.cmd mcp-config codex --workspace "C:\TR작업"
```

출력된 `[mcp_servers.tr]` 항목을 Codex의 `config.toml`에 추가한 뒤 새 세션을 시작하세요. `mcp-config claude`는 Claude Desktop의 `mcpServers`에 추가할 JSON을 출력합니다. `mcp` 명령은 클라이언트가 표준 입출력 방식으로 직접 시작하며 외부 API 키가 필요 없습니다. MCP의 문서 경로는 연결할 때 지정한 작업 폴더의 범위 안에서 지정합니다. [Codex MCP 설정](https://learn.chatgpt.com/docs/extend/mcp?surface=cli) · [MCP 표준 입출력](https://modelcontextprotocol.io/specification/2025-11-25/basic/transports#stdio)

| MCP 도구 | AI가 하는 일 |
| --- | --- |
| `tr_export` | 지정한 문서를 읽고 프로젝트와 원고를 생성합니다. 이후 단계에는 응답의 `project` 경로를 사용합니다. |
| `tr_inspect` | 원본 형식, 프로젝트 ID, 원고·안내·서식 정보의 위치를 확인합니다. |
| `tr_read` | 내용을 읽습니다. 긴 원고는 반환된 `next_offset`으로 이어서 읽습니다. |
| `tr_plan` | 수정 원고, 편집 파일 또는 `operations` 배열을 받아 실제 적용 가능한 명령을 확인합니다. |
| `tr_apply` | 같은 편집 입력을 받아 결과 문서를 저장합니다. |

연결한 AI에게 “작업 폴더의 `문제지.hwp`를 열고, 첫 번째 문제의 ‘적절하지 않은’에 밑줄을 적용한 뒤 `문제지_교정.hwp`로 저장해 줘”라고 요청하면 위 도구를 순서대로 호출할 수 있습니다. AI는 명령 문법이 필요할 때 `tr_read`에서 `part`를 `guide`로 지정합니다. 실제 한글 파일의 쪽과 줄 배치는 한글이 저장할 때 다시 계산합니다.

## 개발과 검증

대화형 앱의 편집 엔진을 별도 패키지에 포함했습니다. HML 입출력과 작업용 폴더 처리는 이 프로그램에서 구현했습니다. MCP는 초기화 방식과 요청별 메타데이터 방식을 모두 지원하는 로컬 stdio 서버입니다. [기반 TR 커밋](https://github.com/immanuelkant616-stack/Hancom-File-Conversion-Program-for-AI/commit/bb959f184e8fbf9dbb6d911700a217edd295c836) · [MCP 호환성 규격](https://modelcontextprotocol.io/specification/2026-07-28/basic/versioning)

```powershell
python -m unittest discover -s tests -v
```
