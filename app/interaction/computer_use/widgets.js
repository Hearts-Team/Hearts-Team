// Browser Use ax.py and browser-harness dropdowns.md, adapted for Playwright.
// These are worker-owned operations. The model never supplies selectors or script.
({visible, clean, name, controls, roots, forms, searchForm}) => {
  const {hostname: host, pathname: path} = location;
  const usable = n => visible(n) && !n.matches(":disabled,[readonly]") &&
    !n.closest("[aria-disabled=true],[inert],[contenteditable=true]");
  const local = n => !n.closest("a,form,[contenteditable]") && !n.form &&
    !n.matches("[form],[formaction],[formmethod],[formtarget]") &&
    !n.querySelector("input,textarea,a[href],button[type=submit]");
  const safeButton = n => local(n) && n.matches('button[type=button],button:not([type]),div[role=button],span[role=button],div[role=combobox],span[role=combobox]');
  const add = (node, info, action, mode, choices = [], query = null, endpoint = null) => {
    const state = [node, ...choices].map(n => [n, n.value, n.checked]);
    controls.push({node, info, action, mode, state, choices, query, endpoint});
  };
  const button = (n, label, mode) => add(n, {name:label,role:"button"}, "view", mode);
  const options = (node, label, choices, labels, mode, action="pick") => {
    if (!choices.length || labels.some(s=>!s || s.length>100)) return;
    add(node,{name:label,role:action==="pick"?"listbox":"grid",options:labels},action,mode,choices);
  };
  const search = {
    "www.naver.com": ["input#query","네이버 통합검색"],
    "www.dcinside.com": ["input#preSWord","디시인사이드 통합검색"],
    "map.naver.com": ["input[id^=input_search][role=combobox]","네이버 지도 장소 검색"],
    "map.kakao.com": ['input[id="search.keyword.query"]',"카카오맵 장소 검색"]
  }[host];
  if (search && (path === "/" || (host === "map.naver.com" && /^\/p(?:\/|\/search\/.*)?$/.test(path)))) {
    const fields = [...document.querySelectorAll(search[0])].filter(usable);
    if (fields.length === 1 && /^(text|search)$/.test(fields[0].type)) {
      const n = fields[0];
      add(n,{role:"searchbox",name:search[1],filled:!!n.value,dynamic:true},"fill","quick",[],n);
    }
  }
  if (host === "map.kakao.com" || host === "map.naver.com") {
    const items = [...document.querySelectorAll("a,button")].filter(n=>usable(n) &&
      clean(n.innerText)==="길찾기" && !n.form && (!n.hasAttribute("href") || n.getAttribute("href")==="#"));
    if (items.length===1) button(items[0],"길찾기","directions");
  }
  if (host === "www.korail.com" && path === "/intro") {
    for (const n of document.querySelectorAll("button")) {
      if (usable(n) && clean(n.innerText)==="열차조회" && n.type==="button")
        button(n,"열차조회","timetable");
    }
  }
  if (host === "etk.srail.kr" && path === "/main.do") {
    for (const n of document.querySelectorAll("select#dptRsStnCd,select#arvRsStnCd,select#dptTm")) {
      if (!usable(n) || !/^(출발역|도착역|출발시각) 선택$/.test(name(n))) continue;
      add(n,{role:"combobox",name:name(n),options:[...n.options].filter(o=>!o.disabled && o.value)
        .slice(0,64).map(o=>clean(o.label)),selected:clean(n.selectedOptions[0]?.label)},"pick","station");
    }
    for (const n of document.querySelectorAll("button[type=button]")) {
      if (usable(n) && name(n)==="달력 열기") button(n,name(n),"popup");
    }
    const form = document.getElementById("search-form");
    if (form instanceof HTMLFormElement && form.method === "post" &&
        form.action === "https://etk.srail.kr/hpg/hra/01/selectScheduleList.do?pageId=TK0101010000") {
      const field = key => form.elements.namedItem(key);
      const dep = field("dptRsStnCd"), arr = field("arvRsStnCd");
      const submit = [...form.querySelectorAll("button[type=button]")]
        .filter(n=>n.form===form && usable(n) && clean(n.innerText)==="조회" &&
          !n.matches("[formaction],[formmethod],[formtarget],[formenctype]"));
      if (submit.length===1 && dep?.selectedOptions?.length===1 && arr?.selectedOptions?.length===1) {
        const trip = {departure:dep.value, arrival:arr.value,
          from:clean(dep.selectedOptions[0].label), to:clean(arr.selectedOptions[0].label),
          day:field("dptDt")?.value, time:field("dptTm")?.value};
        add(submit[0],{role:"button",name:"열차 조회",trip},"lookup","schedule");
      }
    }
  }
  // A rendered SRT day has a distinct full date even if several months show "25".
  // Read the date only. Never evaluate inline handlers from a page.
  if (host==="etk.srail.kr" && path==="/hpg/hra/01/selectCalendarInfo.do") {
    const cells=[], days=[];
    for (const n of document.querySelectorAll('td a[href="#none"]')) {
      const day=/^\s*selectDateInfo\('(\d{4})(\d{2})(\d{2})'\);\s*return false;?\s*$/.exec(n.getAttribute("onclick")||"");
      if (!day || !usable(n) || +n.innerText!==+day[3] || cells.length>=64) continue;
      cells.push(n);
      days.push(day.slice(1).join("-"));
    }
    options(document.body,"출발일",cells,days,"popup-day","date");
  }

  // An overlay must have an unambiguous owner. Re-read it after every render.
  for (const tree of roots) {
    for (const n of tree.querySelectorAll('input[type=date],input[type=month],input[type=week],input[type=time],input[type=datetime-local]')) {
      const label=name(n);
      if (usable(n) && local(n) && /^(날짜|시간|출발일|도착일|시작일|종료일|주차|date|time|week|month|start date|end date)$/i.test(label))
        add(n,{role:"date",name:label,format:n.type,filled:!!n.value},"date","native");
    }
    const owners = [...tree.querySelectorAll("[aria-controls]")].slice(0,128);
    for (const owner of owners) {
      const id = owner.getAttribute("aria-controls");
      const panel = tree.getElementById(id);
      if (!usable(owner) || !id || owners.filter(n=>n.getAttribute("aria-controls")===id).length!==1) continue;
      const label = name(owner);
      if (/비밀번호|이메일|생년|인증|전화|password|email|phone|birth|결제|예약|구매|전송/i.test(label)) continue;
      const form = owner.form;
      if (form && !forms.has(form)) forms.set(form, searchForm(form));
      const fields = form && forms.get(form);
      if (form && !fields) continue;
      // Some frameworks mount the controlled list only after an explicit open.
      const popup = panel?.getAttribute("role") ||
        (owner.getAttribute("aria-expanded")==="false" && owner.getAttribute("aria-haspopup"));
      const list = popup==="listbox";
      const calendar = (popup==="grid" || popup==="dialog") && /달력|날짜|출발일|date|calendar/i.test(label);
      const linkedQuery = fields && fields.get("fill") === owner;
      if (!linkedQuery && !safeButton(owner)) continue;
      if (!calendar && !(list && (linkedQuery || (owner.matches('[role=combobox]') &&
        /검색|정렬|출발|도착|지역|도시|search|sort|city|destination/i.test(label))))) continue;

      if (!panel || !visible(panel)) {
        if (safeButton(owner)) button(owner,label,"expand");
        continue;
      }
      if (calendar) {
        const cells=[], days=[];
        for (const n of panel.querySelectorAll("button,[role=gridcell]")) {
          const day=n.getAttribute("data-date")||n.getAttribute("aria-label")||"";
          if (cells.length>=64 || !usable(n) || !/^\d{4}-\d\d-\d\d$/.test(day) ||
              !local(n) || (!safeButton(n) && !n.matches('div[role=gridcell],td[role=gridcell]'))) continue;
          cells.push(n);
          days.push(day);
        }
        options(owner,label,cells,days,"day","date");
        for (const n of panel.querySelectorAll("button")) {
          if (safeButton(n) && usable(n) && /^(이전|다음)\s*달$|^(next|previous) month$/i.test(name(n)))
            button(n,name(n),"month");
        }
      } else {
        const opts = [...panel.querySelectorAll('[role=option]')].filter(n=>usable(n) &&
            n.closest('[role=listbox]')===panel && local(n) &&
            (n.matches("li,div,span") || safeButton(n))).slice(0,32);
        options(owner,label,opts,opts.map(n=>clean(n.innerText)),"option");
      }
    }
  }
}
