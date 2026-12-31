"""Minimal first-start progress and creation screen, without an agent scheduler."""
import copy
import json
import os
from pathlib import Path
import subprocess
import threading
import tempfile
import sys
from urllib.parse import urlsplit

from python_app import Application,window_geometry,set_window_icon
from localharness import desktop_status, first_start
from localharness.ui_language import native_error,NativeValueError,NativeRuntimeError


class FirstStartWindow(Application):
    def __init__(self,root,places,flow=first_start):
        super().__init__(root,root/'app/resources',None,root)
        self.flow=flow
        self.places=places;self.worker=None;self.opening=False
        self.value={'stage':'starting','label':'Подготовка','steps':desktop_status.steps()}
        self.value_lock=threading.Lock()

    def publish(self,value):
        # A local recovery often finishes before the renderer polls even once.
        # Keep the completed checks with the latest phase, including on errors.
        with self.value_lock:
            steps=list(self.value.get('steps', ()))
            self.value=dict(value,steps=steps)
            step=self.value.pop('completed_step',None)
            if step and step not in steps:steps.append(step)

    def status(self):
        with self.value_lock:return copy.deepcopy(self.value)

    def bridge(self):
        from localharness.ui_language import bootstrap_script
        return super().bridge()+'\n'+bootstrap_script(self.root)

    def profile_step(self,config):
        from localharness.desktop_layout import state
        local = desktop_status.local_memory(config) and not (state(self.root)/'agent-default.json').exists()
        return 'native.desktop.connected' if local else 'native.desktop.configured'

    def prepare(self):
        try:
            result=self.flow.prepare(self.root,places=self.places,progress=self.publish)
            config=self.flow.ensure_config(self.root,places=self.places)
            if result['agent']:
                self.publish({'stage':'completed','label':'Готово','completed_step':self.profile_step(config)})
                from localharness.standalone_relay import ensure_configured
                ensure_configured(self.root,config,self.publish)
            # Leftovers Windows protected from a non-administrator stay visible here.
            self.publish({'stage':'ready' if result['agent'] else 'create','label':'Готово',
                          'cleanup_errors':list(result.get('cleanup_errors') or [])})
        except Exception as error:
            try:
                from localharness.startup_diagnostics import record
                record(self.root,self.places.data,error)
            except Exception:pass  # An unavailable profile must not hide the original error.
            value={'stage':'error','label':'Не удалось завершить подготовку','error':str(error)}
            owned=native_error(error)
            if owned is not None:value['native_error']=owned
            self.publish(value)

    def invoke(self,command,args):
        if command=='first_start':
            if self.worker is None:
                self.worker=threading.Thread(target=self.prepare,name='helene-first-start',daemon=False);self.worker.start()
            return self.status()
        if command=='first_status':return self.status()
        if command=='first_connect' and self.flow is not first_start:
            self.places=self.flow.connect(self.root,str(args.get('path') or ''),places=self.places,progress=self.publish)
            from localharness import owner_stop
            from localharness.standalone_relay import ensure_configured
            if not self.flow.ready(self.root,self.places) or not self.flow.configured(self.root,self.places):
                raise NativeValueError('first_ready','Сначала заверши создание агента')
            config=self.flow.ensure_config(self.root,places=self.places)
            if not owner_stop.stopped():
                ensure_configured(self.root,config,self.publish)
            self.publish({'stage':'ready','label':'Открываем агента','completed_step':self.profile_step(config)})
            return {'connected':True}
        if command=='first_create':
            result=self.flow.create_agent(self.root,args,places=self.places,progress=self.publish)
            self.publish({'stage':'ready','label':'Открываем агента'});return result
        if command=='first_open':
            if self.opening:return {'opening':True}
            if not self.flow.ready(self.root,self.places) or not self.flow.configured(self.root,self.places):
                raise NativeValueError('first_ready','Сначала заверши создание агента')
            self.opening=True
            if sys.platform!='win32':
                self.exiting=True;self.exit_session=False
                if self.window is not None:self.window.destroy()
                return {'opening':True}
            try:
                # A fresh launcher owns normal window readiness. No migration
                # job, observation receipt or previous supervisor participates.
                from localharness.update_process import python_launch
                command,cwd=python_launch([str(self.root/'helene.exe')],self.root)
                process=subprocess.Popen(command,executable=command[0],cwd=cwd,
                    env=dict(os.environ,HELENE_FIRST_WINDOW_VISIBLE='1'),
                    stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,
                    creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
                if process.wait(timeout=100):raise NativeRuntimeError('first_start_unconfirmed','Обычное окно не подтвердило запуск')
                self.exiting=True;self.exit_session=False
                if self.window is not None:self.window.destroy()
                return {'opened':True}
            finally:self.opening=False
        if command=='python_ready':return {'confirmed':True}
        if command in ('python_window','appearance_read'):return super().invoke(command,args)
        raise NativeValueError('first_action','Unavailable first-start action')

    def _handler(self):
        parent=super()._handler();app=self
        class Handler(parent):
            def do_GET(self):
                if urlsplit(self.path).path=='/':
                    if self.headers.get('Host')!=urlsplit(app.origin).netloc:return self.reply(403,{'error':'foreign host'})
                    body=(app.ui/'first-start.html').read_text(encoding='utf-8')
                    body=body.replace('<head>','<head><script>'+app.bridge().replace('</','<\\/')+'</script>',1)
                    return self.reply(200,body.encode(),'text/html; charset=utf-8')
                return super().do_GET()
        return Handler

    def serve(self):
        self.thread=threading.Thread(target=self.server.serve_forever,name='helene-first-window',daemon=True)
        self.thread.start()
        self.backup_thread=threading.Thread(target=lambda:None);self.backup_thread.start()


def main(root,*,places=None,flow=first_start):
    import webview
    root=Path(root).resolve()
    if places is None:places=first_start.places_for(root) if flow is first_start else flow.Places.current(root)
    app=FirstStartWindow(root,places,flow);app.serve()
    try:
        webview.settings['DRAG_REGION_SELECTOR']='.brand'
        webview.settings['DRAG_REGION_DIRECT_TARGET_ONLY']=True
        geometry=window_geometry(webview.screens[0]);geometry.update(width=min(500,geometry['width']),height=min(650,geometry['height']))
        app.window=webview.create_window('Hélène',app.origin,**geometry,min_size=(360,420),
            frameless=True,easy_drag=False,text_select=True,background_color='#f8eee0')
        if sys.platform=='darwin':
            from localharness.cocoa_js_bridge import install
            install(app)
        from localharness.bootstrap_ready import signal
        def loaded():
            app.ui_ready=True;app.publish_control();signal()
        app.window.events.loaded+=loaded
        def shown():
            desktop_status.close()
            set_window_icon(app)
        app.window.events.shown+=shown
        with tempfile.TemporaryDirectory(prefix='agent-view-',ignore_cleanup_errors=True) as storage:
            webview.start(gui='qt' if sys.platform.startswith('linux') else None,private_mode=True,storage_path=storage)
    finally:
        # Preparation is mechanical and must settle even if the view closes.
        if app.worker is not None:app.worker.join()
        app.close()
        try:app.control_file.parent.rmdir()
        except OSError:pass
    if app.opening and sys.platform!='win32':
        from localharness.python_platform import desktop_argv
        command=desktop_argv(root,['--root',str(root)])
        os.execv(command[0],command)
    return 0
