/* admin_write.js — 저장·삭제(쓰기) 요청의 관리자 비밀번호 (2026-12-09).
 * 서버가 401 admin_required 를 주면 비밀번호를 묻고 X-Admin-Password 헤더로 한 번 다시 보낸다.
 * 비밀번호는 이 브라우저 탭의 sessionStorage 에만 둔다. 조회(GET)는 건드리지 않는다. app.js 보다 먼저 로드. */
(function () {
    "use strict";
    const KEY = "ttAdminPw";
    const orig = window.fetch.bind(window);
    const isWrite = (url, opt) => typeof url === "string" && url.startsWith("/api/") && opt && /^(POST|PUT|DELETE)$/i.test(opt.method || "");
    const withPw = (opt, pw) => (pw ? { ...opt, headers: { ...(opt.headers || {}), "X-Admin-Password": pw } } : opt);

    function ask(wrong) {
        return new Promise((resolve) => {
            const d = document.createElement("dialog");
            d.className = "aw-dialog";
            d.innerHTML = `<form method="dialog">
                <label for="aw-pw">관리자 비밀번호</label>
                <p class="aw-msg" role="alert">${wrong ? "비밀번호가 맞지 않습니다." : "저장·삭제는 관리자만 할 수 있습니다."}</p>
                <input id="aw-pw" type="password" autocomplete="current-password" pattern="[ -~]+" title="영문·숫자·기호만" required>
                <div class="aw-btns"><button type="button" class="aw-cancel">취소</button><button type="submit" value="ok">확인</button></div></form>`;
            const input = d.querySelector("input");
            d.querySelector(".aw-cancel").addEventListener("click", () => d.close(""));
            d.addEventListener("close", () => { const v = d.returnValue === "ok" ? input.value : null; d.remove(); resolve(v); });
            document.body.appendChild(d);
            d.showModal();
            input.focus();
        });
    }

    const needsPw = (res) => (res.status === 401
        ? res.clone().json().then(j => j.error === "admin_required").catch(() => false) : Promise.resolve(false));

    window.fetch = async function (url, opt) {
        if (!isWrite(url, opt)) return orig(url, opt);
        let pw = sessionStorage.getItem(KEY);
        let res = await orig(url, withPw(opt, pw));
        if (!(await needsPw(res))) return res;
        const next = await ask(!!pw);
        if (!next) return res;
        res = await orig(url, withPw(opt, next));
        if (await needsPw(res)) sessionStorage.removeItem(KEY);
        else sessionStorage.setItem(KEY, next);
        return res;
    };
})();
