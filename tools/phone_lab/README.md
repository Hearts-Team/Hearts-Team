# 휴대폰 시험 서버

1. Docker Compose를 켜고 서버 저장소 루트에서 실행해요. 로컬 수신기(`test_receiver.py`)와 동시에 켜지 마세요.

   ```sh
   uv run --locked python -m tools.phone_lab up --scripted
   ```

   `127.0.0.1:18081`에서 실제 공용 앱과 임시 PostgreSQL을 사용해요. Google 계정·일정과 통화는 가상이라 실제로 전화를 걸지 않아요. `--scripted`를 빼면 환경 변수 `OPENAI_API_KEY`로 OpenAI에 요청을 보내고 비용이 들어요. 시험용 데이터만 입력하세요.

2. 다른 터미널에서 시험 기기를 연결하고 클라이언트의 `android/`에서 실행해요.

   ```sh
   adb reverse tcp:18081 tcp:18081
   ./gradlew :app:installQa
   ```

   `qa` 앱을 열고 **Google로 로그인**을 누르세요. 키로 로그인하려면 서버가 출력한 경로의 파일에서 키를 가져오세요. 두 방식 모두 같은 시험 계정이에요. `--state DIR`로 키 파일을 둘 폴더를 지정할 수 있어요. `--port`를 바꾸면 `adb reverse`의 두 번째 포트도 바꿔 주세요.

3. `--scripted`에서는 `안녕`, `매장에 전화해 줘`, `오전과 오후 중에 골라 줘`로 대화·승인·질문을 확인해요. `장바구니에 담아 줘`는 앱 이름을 묻고, `설정 앱에서 설정 확인`은 기기 작업을 요청해요. 오늘의 질문에 답한 뒤 채팅을 다시 열면 제안을 확인할 수 있어요.

4. 서버 터미널에서 `Ctrl-C`를 누르면 서버가 종료되고 임시 DB와 키 파일이 지워져요. `adb reverse --remove tcp:18081`로 연결도 해제하세요.
