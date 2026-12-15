import json, sys, urllib.request, websocket

def page_ws(port=9222):
    with urllib.request.urlopen(f"http://127.0.0.1:{port}/json", timeout=5) as r:
        for t in json.load(r):
            if t.get("type") == "page":
                return t["webSocketDebuggerUrl"]
    raise SystemExit("no page target")

class CDP:
    def __init__(self, port=9222):
        self.ws = websocket.create_connection(page_ws(port), timeout=900, suppress_origin=True)
        self.n = 0

    def send(self, method, **params):
        self.n += 1
        self.ws.send(json.dumps({"id": self.n, "method": method, "params": params}))
        while True:
            msg = json.loads(self.ws.recv())
            if msg.get("id") == self.n:
                if "error" in msg:
                    raise RuntimeError(msg["error"])
                return msg["result"]

    def ev(self, expr, await_promise=True, timeout_ms=60000, user_gesture=False):
        r = self.send(
            "Runtime.evaluate",
            expression=expr,
            awaitPromise=await_promise,
            returnByValue=True,
            timeout=timeout_ms,
            userGesture=user_gesture,
        )
        if "exceptionDetails" in r:
            ex = r["exceptionDetails"]
            raise RuntimeError(ex.get("exception", {}).get("description") or ex.get("text"))
        return r.get("result", {}).get("value")

if __name__ == "__main__":
    c = CDP()
    src = sys.stdin.read() if len(sys.argv) < 2 else sys.argv[1]
    if src.startswith("@"):
        src = open(src[1:]).read()
    print(json.dumps(c.ev(src), ensure_ascii=False, indent=2, default=str))
