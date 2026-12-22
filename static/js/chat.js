// AFIT · chat.js: send without reloading, poll for new messages every few seconds.
(function () {
    var root = document.getElementById('chat');
    if (!root) return;

    var log = document.getElementById('chat-log');
    var form = document.getElementById('chat-form');
    var input = document.getElementById('chat-input');
    var chips = document.getElementById('chips');
    var pollUrl = root.dataset.poll, sendUrl = root.dataset.send;
    var lastId = parseInt(root.dataset.last || '0', 10);
    var busy = false;

    function scrollDown() { log.scrollTop = log.scrollHeight; }

    function addBubble(m) {
        if (log.querySelector('[data-id="' + m.id + '"]')) return;     // already shown
        var empty = log.querySelector('.chat-empty'); if (empty) empty.remove();
        if (chips) { chips.remove(); chips = null; }
        var b = document.createElement('div');
        b.className = 'bubble ' + (m.mine ? 'mine' : 'theirs');
        b.dataset.id = m.id;
        var body = document.createElement('div'); body.className = 'bubble-body'; body.textContent = m.body;   // textContent: never HTML
        var time = document.createElement('div'); time.className = 'bubble-time'; time.textContent = m.time;
        b.appendChild(body); b.appendChild(time);
        log.appendChild(b);
        if (m.id > lastId) lastId = m.id;
    }

    function poll() {
        if (document.hidden) return;
        fetch(pollUrl + '?after=' + lastId, { credentials: 'same-origin', headers: { 'X-Requested-With': 'fetch' } })
            .then(function (r) { return r.ok ? r.json() : null; })
            .then(function (d) {
                if (!d || !d.messages.length) return;
                var atBottom = log.scrollHeight - log.scrollTop - log.clientHeight < 80;
                d.messages.forEach(addBubble);
                if (atBottom) scrollDown();
            })
            .catch(function () {});
    }

    form.addEventListener('submit', function (e) {
        e.preventDefault();
        var text = input.value.trim();
        if (!text || busy) return;
        busy = true;
        fetch(sendUrl, {
            method: 'POST', credentials: 'same-origin',
            headers: { 'X-Requested-With': 'fetch', 'Content-Type': 'application/x-www-form-urlencoded' },
            body: 'body=' + encodeURIComponent(text)
        })
        .then(function (r) { return r.json().then(function (j) { return { ok: r.ok, j: j }; }); })
        .then(function (res) {
            if (res.ok) { addBubble(res.j.message); input.value = ''; input.style.height = ''; scrollDown(); }
            else { alert(res.j.error || 'Could not send.'); }
        })
        .catch(function () { alert('Network problem. Try again.'); })
        .then(function () { busy = false; input.focus(); });
    });

    // Enter sends, Shift+Enter = new line. Textarea grows a little.
    input.addEventListener('keydown', function (e) {
        if (e.key === 'Enter' && !e.shiftKey) { e.preventDefault(); form.requestSubmit(); }
    });
    input.addEventListener('input', function () { input.style.height = 'auto'; input.style.height = Math.min(input.scrollHeight, 120) + 'px'; });

    if (chips) chips.addEventListener('click', function (e) {
        if (e.target.classList.contains('chip')) { input.value = e.target.textContent; input.focus(); }
    });

    scrollDown();
    setInterval(poll, 4000);
    document.addEventListener('visibilitychange', function () { if (!document.hidden) poll(); });
})();
