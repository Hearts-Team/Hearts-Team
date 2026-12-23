// Playwright passes one candidate at a time, including fields inside open shadow roots.
// Only return nodes to mask. Never copy values into the observation or mark up the page.
(() => {
  function publicField(el) {
    if (location.protocol !== "https:" || window.top.location.origin !== location.origin) return false;
    const tag = el.localName;
    const type = tag === "input" ? el.type : tag;
    if (!/^(text|search|textarea|submit|select|date|time|month|week|datetime-local|range|number)$/.test(type))
      return false;
    const attr = key => el.getAttribute(key) || "";
    // Specific autocomplete tokens identify contact, credential or payment fields.
    if (!/^(on|off)?$/i.test(attr("autocomplete").trim())) return false;
    const referenced = key => attr(key).split(/\s+/)
      .map(id => id && el.getRootNode().getElementById(id)?.textContent).join(" ");
    const labels = [attr("aria-label"), referenced("aria-labelledby"), attr("placeholder"), attr("title"),
      ...Array.from(el.labels || [], label => label.textContent)].join(" ");
    const hints = [el.id, el.name, labels, referenced("aria-describedby")].join(" ").normalize("NFKC").toLowerCase();
    const compact = hints.replace(/[\s._-]+/g, "");
    if (/비밀|비번|인증|암호|카드|보안코드|생년|주민|전화|휴대폰|이메일|로그인|결제/.test(compact) ||
        /password|passwd|passcode|otp|onetime|verification|verifycode|pincode|authcode|securitycode/.test(compact) ||
        /card|ccnum|cvc|cvv|csc|birth|email|phone|login|token|secret|apikey/.test(compact) ||
        /(?:^|[^a-z])(pin|pwd|cc|tel|dob)(?:$|[^a-z])/i.test(hints)) return false;
    if (el.form?.querySelector('input[type=password],[autocomplete~="one-time-code" i],[autocomplete*="cc-" i]'))
      return false;

    if (el.value?.length > 200) return false;
    const value = (el.value || "").normalize("NFKC").trim();
    if (/(?:\d[ -]*){9,}/.test(value) || /\S+@\S+\.\S+/.test(value)) return false;
    if (type === "submit") return /^(검색|검색하기|조회|찾기|search|find)$/i.test(value);
    const key = (el.name || el.id).toLowerCase().replace(/[._-]/g, "");
    if (/^(search|text|textarea)$/.test(type)) {
      const query = type === "search" || attr("role") === "searchbox" ||
        /^(q|query|keyword|search|searchquery|searchkeywordquery|presword|inputsearch\d*)$/.test(key) ||
        /검색|찾기|\bsearch\b/i.test(labels);
      if (query) return !/^(?:\d[ -]*){4,8}$/.test(value);
      if (type === "textarea") return false;
    }
    if (type === "select")
      return /^(sort|sortby|order|category|filter|dptrsstncd|arvrsstncd|dpttm)$/.test(key) ||
        /정렬|카테고리|출발역|도착역|출발시각|\b(sort|category|filter)\b/i.test(labels);
    if (/^(number|range|text)$/.test(type))
      return /^(minprice|maxprice|price|pricemin|pricemax)$/.test(key) ||
        /가격|최저가|최고가|\bprice\b/i.test(labels);
    return /^(date|startdate|enddate|time|month|week|datetime)$/.test(key) ||
      /출발일|도착일|시작일|종료일|날짜|시간|주차|\b(date|time|month|week)\b/i.test(labels);
  }

  function masked(el) {
    try {
      return !publicField(el);
    } catch {
      // In particular, cross-origin frames cannot inspect the top origin.
      return true;
    }
  }
  return {
    query: el => masked(el) ? el : null,
    queryAll: el => masked(el) ? [el] : []
  };
})()
