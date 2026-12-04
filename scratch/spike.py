import json, threading, time, sys, os
import webview
ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..'))
log = []
win = None
def env(t, name, payload, rid=None):
    return {"protocol":"1.0","type":t,"name":name,"request_id":rid,"timestamp":int(time.time()*1000),"payload":payload}
class Api:
    def send_command(self, message_json):
        m = json.loads(message_json); log.append(('cmd', m['name']))
        if m['name'] == 'app.get_state':
            threading.Thread(target=after_ready, daemon=True).start()
            return json.dumps(env('response', m['name'], {"ok":True,"error":None,"data":{"app":{"status":"ready","message":None},"track":None}}, m['request_id']))
        return json.dumps(env('response', m['name'], {"ok":False,"error":"UNKNOWN_COMMAND","data":None}, m['request_id']))
def after_ready():
    time.sleep(0.5)
    trk = {"track_id":"t-1","title":"Spike \"</script> 'x' ","artist":"A","album":"","duration_ms":200000,"source_app":"X","artwork":None}
    win.evaluate_js("window.__APP__.receive(" + json.dumps(env('event','track.changed',trk), ensure_ascii=True) + ")")
    time.sleep(0.8)
    log.append(('ui', win.evaluate_js("document.getElementById('ui').innerText")))
    log.append(('fatal', win.evaluate_js("document.getElementById('fatal').hidden")))
    log.append(('has_api', win.evaluate_js("!!(window.pywebview && window.pywebview.api && window.pywebview.api.send_command)")))
    win.destroy()
def main():
    global win
    win = webview.create_window('spike', url=os.path.join(ROOT,'frontend','index.html'), js_api=Api(), width=600, height=400, frameless=True)
    threading.Timer(25, lambda: (log.append(('timeout',None)), win.destroy())).start()
    webview.start(http_server=True, debug=False)
    print(json.dumps(log, indent=1))
main()
