"""Disposable in-process display for the trusted local Studio client.

Only the reviewed controller can issue a turn. The offline view accepts text
only, cannot call the host, and cannot start a sensor, Chat or any provider.
The host calls refresh on authority changes and at least twice per second.
"""
from .private_access_r7 import require, valid_id

_PAGE = """<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; base-uri 'none';
 form-action 'none'; frame-src 'none'; object-src 'none'; style-src 'unsafe-inline'">
<title>Private Studio · DDD</title>
<style>body{background:#0a1927;color:#e7f6ff;font:17px/1.5 system-ui;margin:5vw}
main{max-width:42em;margin:auto}small{color:#74e6cb}p{color:#a8c3db}
h1{font-size:1.2em}article{font-size:1.45em}</style></head>
<body><main><small>VP3 · Private Studio</small><section aria-live="polite"></section></main></body></html>"""


class ProtectedPanel:
    """Ephemeral output port. No user text, claims or grants enter from the DOM."""
    def __init__(self, browser):
        self._context = browser.new_context(offline=True, permissions=[], service_workers="block",
                                             accept_downloads=False)
        self._page = self._context.new_page()
        self._page.set_content(_PAGE)
        self._owner = None
        self._turn = None
        self._page.evaluate("""() => {
          const empty=()=>{document.querySelector('section').replaceChildren()};
          window.addEventListener('pagehide',empty);
          window.addEventListener('blur',empty);
          document.addEventListener('visibilitychange',empty);
        }""")

    def available(self):
        try:
            return (not self._page.is_closed() and self._page.url == "about:blank"
                    and self._page.evaluate("!document.hidden && document.hasFocus()"))
        except Exception:
            return False

    def clear(self):
        if self._owner is not None:
            self._owner.cancel(self._turn)
            self._owner = self._turn = None
        if not self._page.is_closed():
            self._page.evaluate("document.querySelector('section').replaceChildren()")

    def present(self, service, turn):
        """Consume one result for both the private conversation and its DDD detail."""
        require(valid_id(turn))
        self.clear()
        if not self.available():
            service.cancel(turn)
            return None
        delivery = service.deliver(turn)
        if delivery.receipt != turn:
            return delivery
        if not service.visible(turn) or not self.available():
            service.cancel(turn)
            return None
        self._owner, self._turn = service, turn
        result = delivery.result
        # No HTML, attribute interpolation, event bus, DOM IDs derived from
        # records, prompt history, diagnostic payloads or browser-side storage.
        self._page.evaluate("""fields=>{
          if(document.hidden || !document.hasFocus())return;
          const section=document.querySelector('section');
          const tags=['h1','article','p','small','p','p'];
          for(const [index,text] of fields.entries()){
            const node=document.createElement(tags[index]);
            node.textContent=text;section.appendChild(node);
          }
          clearTimeout(window.expiry);
          window.expiry=setTimeout(()=>section.replaceChildren(),1250);
        }""", [result.question, result.answer, result.limit, result.source+" · "+result.date,
               *delivery.reports])
        if not self.refresh():
            return None
        return delivery

    def refresh(self):
        if (self._owner is not None and self.available() and self._owner.visible(self._turn)
                and self._page.evaluate("""()=>{
                  const section=document.querySelector('section');
                  if(document.hidden||!document.hasFocus()||!section.childElementCount)return false;
                  clearTimeout(window.expiry);
                  window.expiry=setTimeout(()=>section.replaceChildren(),1250);
                  return true;
                }""")):
            return True
        self.clear()
        return False

    def close(self):
        try:
            self.clear()
        finally:
            self._context.close()
