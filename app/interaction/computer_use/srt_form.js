// Executed in a short-lived isolated Chromium world. The page cannot call
// the reporting binding. Observe the site's own form submission, never alter it.
(trip) => {
  const form = document.getElementById("search-form");
  const endpoint = location.origin + "/hpg/hra/01/selectScheduleList.do?pageId=";
  const valid = (node, action) => node instanceof HTMLFormElement && node.method === "post" &&
    node.enctype === "application/x-www-form-urlencoded" && (!node.target || node.target === "_self") &&
    node.action === action;
  const button = [...(form?.elements || [])].filter(n => n.tagName === "BUTTON" &&
    n.type === "button" && n.innerText.trim() === "조회");
  if (button.length !== 1 || !valid(form, endpoint + "TK0101010000") ||
      !form.contains(button[0]) || button[0].matches("[formaction],[formmethod],[formtarget],[formenctype]"))
    return false;

  // Validate all successful fields before dispatch and once more during the
  // submit event. Only the site's fixed, single-adult timetable defaults apply.
  function matches(final) {
    const expected = {
      stlbTrnClsfCd:"05", trnGpCd:"109", seatAttCd:"015", isRequest:"Y", key:"", srchDvNm:"",
      psgNum:final ? "1" : "", psgInfoPerPrnb1:final ? "1" : "", psgInfoPerPrnb5:final ? "0" : "",
      dptRsStnCd:trip.departure, arvRsStnCd:trip.arrival, dptDt:trip.day, dptTm:trip.time
    };
    const elements = [...form.elements].filter(n => n.name);
    if (elements.length !== Object.keys(expected).length ||
        new Set(elements.map(n => n.name)).size !== elements.length) return false;
    return elements.every(n => {
      if (!Object.hasOwn(expected,n.name) || n.matches(":disabled") || !form.contains(n)) return false;
      const type = {dptRsStnCd:"select-one",arvRsStnCd:"select-one",dptDt:"text",dptTm:"select-one"};
      if (n.type !== (type[n.name] || "hidden")) return false;
      // SR populates its own hidden queue field after the click. Never accept
      // a prefilled key, expose it to the planner or generate one ourselves.
      if (n.name === "key") return final ? /^[\x21-\x7e]{1,512}$/.test(n.value) : !n.value;
      if (n.name === "dptDt") return [trip.day,trip.day.replaceAll(".","")].includes(n.value);
      if (n.name === "dptRsStnCd" && n.selectedOptions[0]?.label.trim() !== trip.from) return false;
      if (n.name === "arvRsStnCd" && n.selectedOptions[0]?.label.trim() !== trip.to) return false;
      return n.value === expected[n.name];
    });
  }
  if (!matches(false)) return false;
  let armed = false;
  document.addEventListener("click", e => {
    armed = e.isTrusted && e.composedPath().includes(button[0]) &&
      valid(form, endpoint + "TK0101010000") && matches(false);
  }, {capture:true, once:true});
  document.addEventListener("formdata", e => {
    if (!armed || !e.isTrusted || !valid(form,endpoint + "TK0101011000") || !matches(true)) return;
    const outgoing = e.target;
    if (!valid(outgoing, outgoing.action)) return;
    const pairs = [...e.formData];
    if (outgoing === form) {
      if (pairs.length !== 13 || new Set(pairs.map(([k]) => k)).size !== pairs.length ||
          pairs.some(([k,v]) => form.elements.namedItem(k)?.value !== v)) return;
    } else {
      // The official page can wrap this submission in a short-lived transport form.
      if (pairs.length !== 1 || pairs[0][0] !== "jba_" || typeof pairs[0][1] !== "string" ||
          !pairs[0][1] || pairs[0][1].length > 8192) return;
    }
    armed = false;
    window.heartsSchedule(JSON.stringify([outgoing.action, new URLSearchParams(e.formData).toString()]));
  }, {capture:true, once:true});
  return true;
}
