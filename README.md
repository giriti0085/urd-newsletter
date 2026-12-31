# 정비사업 아침 뉴스레터 (GitHub Pages + Actions 자동화)

국토교통부와 서울특별시의 정비사업(재개발·재건축·신속통합기획·모아타운·도심복합개발·주택공급 등) 보도자료를 **매시간 자동으로 수집**해, 스마트폰과 PC에서 바로 열어볼 수 있는 무료 뉴스레터 웹페이지입니다.

## 포함된 파일 구성

```text
.
├── .github/workflows/update.yml   # 매시간 자동 실행 + 수동 실행 워크플로우
├── data/briefings.json            # 날짜별 누적 저장소 (최근 30일 유지, 중복 제거)
├── templates/index.html           # 반응형 웹페이지 원본 템플릿
├── index.html                     # GitHub Pages에 바로 표시되는 완성 페이지 (초기 샘플 포함)
├── fetch_briefing.py              # 보도자료 수집·필터링·HTML 생성 스크립트
├── requirements.txt               # 필요한 Python 패키지 목록
└── README.md                      # 설치 가이드 (지금 읽고 있는 문서)
```

---

## 비개발자도 따라 하는 4단계 설치 가이드

### 1단계: GitHub 저장소 만들기 (무료)
1. [GitHub](https://github.com)에 로그인합니다. (계정이 없다면 무료 가입)
2. 오른쪽 위 **`+`** 버튼 → **`New repository`**를 클릭합니다.
3. **Repository name**에 원하는 이름(예: `urban-renewal-newsletter`)을 영문으로 입력합니다.
4. 무료 GitHub Pages 사용을 위해 **`Public`**을 선택한 뒤 **`Create repository`**를 클릭합니다.

### 2단계: 압축 파일 안의 파일 전체 업로드하기
1. 내려받은 `urban_renewal_newsletter_github.zip` 파일의 압축을 풉니다.
2. 새 저장소 화면에서 **`uploading an existing file`** 링크를 누르거나, 저장소 상단 **`Add file` → `Upload files`**를 클릭합니다.
3. 압축을 푼 폴더 **안의 모든 파일과 폴더**(`.github`, `data`, `templates`, `fetch_briefing.py`, `index.html`, `requirements.txt`, `README.md`)를 드래그해 올립니다.
   - **주의 (숨김 폴더 확인)**: Windows 탐색기나 Mac Finder에서 `.github` 폴더가 숨겨져 있을 수 있습니다. 파일이 안 보이면
     - **Windows**: 탐색기 상단 `보기 → 표시 → 숨긴 항목` 체크
     - **Mac**: `Cmd + Shift + .` (마침표) 키를 눌러 숨김 폴더 표시
4. 아래쪽 **`Commit changes`** 버튼을 클릭해 저장합니다.

### 3단계: GitHub Pages 켜기 & Actions 권한 허용하기
1. **GitHub Pages 켜기**
   - 저장소 상단 **`Settings`** → 왼쪽 메뉴 **`Pages`** 클릭
   - **Source**는 `Deploy from a branch`
   - **Branch**는 `main` / `/ (root)`로 선택 후 **`Save`** 클릭
   - 1~2분 뒤 상단에 `https://<아이디>.github.io/urban-renewal-newsletter/` 주소가 생성됩니다. (초기 샘플 데이터 12/31, 12/30 화면이 바로 보입니다!)
2. **Actions 쓰기 권한 허용하기**
   - 저장소 상단 **`Settings`** → 왼쪽 메뉴 **`Actions` → `General`** 클릭
   - 맨 아래 **Workflow permissions**에서 **`Read and write permissions`** 선택 후 **`Save`** 클릭
3. **첫 수동 실행 테스트**
   - 저장소 상단 **`Actions`** 탭 클릭 → 왼쪽 **`Update Urban Renewal Briefing`** 선택 → 오른쪽 **`Run workflow`** 버튼 클릭!
   - 초록색 체크 표시가 뜨면 자동 갱신 준비가 끝난 것입니다. 이후에는 매시간 정각(`0 * * * *`)에 자동으로 실행됩니다.

### 4단계: 스마트폰·PC 홈 화면에 아이콘 추가하기
- **iPhone (Safari)**: 생성된 GitHub Pages 주소로 접속 → 하단 공유 버튼(`↑`) → **`홈 화면에 추가`**
- **Android (Chrome)**: 주소로 접속 → 오른쪽 위 점 3개(`⋮`) → **`홈 화면에 추가`**
- **PC (Chrome/Edge)**: 주소창 오른쪽 설치/별표 아이콘 또는 북마크바에 등록해 매일 아침 클릭 한 번으로 열어보세요.

---

## 공식 홈페이지 차단(해외 IP 제한) 시 대처 팁

GitHub Actions 서버는 해외 IP를 사용하므로 국토교통부(`molit.go.kr`)나 서울특별시(`opengov.seoul.go.kr`, `news.seoul.go.kr`)가 간헐적으로 자동 요청을 차단하거나 시간 초과(timeout)를 일으킬 수 있습니다.

1. **자동 폴백 기본 내장**: `fetch_briefing.py`는 1차 공식 사이트 접속에 실패하면 자동으로 **대한민국 정책브리핑(`korea.kr`) RSS**를 조회해 대체 수집합니다.
2. **기존 데이터 안전 보존**: 모든 사이트가 일시적으로 차단되더라도 기존 `data/briefings.json`과 `index.html`을 덮어쓰지 않고 그대로 유지합니다.
3. **링크 배지 구분 확인**:
   - **`공식 원문`**: 개별 보도자료 상세 페이지로 바로 연결됩니다.
   - **`보도자료 게시판`**: 개별 원문 주소가 확인되지 않아 해당 기관의 공식 보도자료 목록 페이지로 안전하게 연결됩니다.
4. **내 컴퓨터에서 직접 실행하고 싶을 때(국내 IP 활용)**:
   ```bash
   pip install -r requirements.txt
   python fetch_briefing.py --dry-run   # 수집·렌더링 테스트
   python fetch_briefing.py             # 실제 저장 및 index.html 생성
   ```
   생성된 `data/briefings.json`과 `index.html`을 저장소에 올리면 즉시 반영됩니다.
5. **샘플 데이터 정리하기**: 자동 수집 기사가 충분히 쌓인 뒤 초기 샘플 4건을 지우고 싶다면 `data/briefings.json`에서 `"id"`가 `"sample-"`로 시작하는 항목만 삭제하고 `python fetch_briefing.py --render-only`를 실행하시면 됩니다.
