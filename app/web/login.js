const form = document.querySelector("#login");
const input = document.querySelector("#apiKey");
const error = document.querySelector("#loginError");
const submit = form.querySelector("button");

form.onsubmit = async event => {
  event.preventDefault();
  if (submit.disabled) return;
  const key = input.value.trim();
  input.value = "";
  error.textContent = "";
  submit.disabled = true;
  submit.textContent = "확인 중…";
  try {
    if (!/^hearts_dev_[A-Za-z0-9_-]{43}$/.test(key)) {
      error.textContent = "발급받은 API 키 전체를 입력하세요.";
      return;
    }
    const response = await fetch("/login", {
      method: "POST", headers: {"X-API-Key": key}, redirect: "error",
    });
    if (response.status === 204) {
      location.replace("/");
      return;
    }
    if (response.status === 401) {
      error.textContent = "키가 잘못되었거나 만료 또는 폐기되었습니다.";
    } else if (response.status === 429) {
      error.textContent = "로그인 요청이 많습니다. 잠시 후 다시 시도하세요.";
    } else {
      error.textContent = "로그인할 수 없습니다. 서버 관리자에게 문의하세요.";
    }
  } catch {
    error.textContent = "서버에 연결할 수 없습니다. 네트워크를 확인하세요.";
  } finally {
    submit.disabled = false;
    submit.textContent = "로그인";
    input.focus();
  }
};
