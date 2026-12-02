"""VP3 S31 local bench UI; never auto-connects or streams media off-board."""
from __future__ import annotations
from datetime import datetime
import json
import sys
from pathlib import Path
import threading
import tkinter as tk
from tkinter import filedialog,messagebox,ttk
sys.dont_write_bytecode=True
from s31_bench import COMMANDS,SerialBench,operation_succeeded,report,safe_report_write

class BenchGUI(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title('VP3 Screen + Camera Bench v0.3.1')
        self.geometry('790x575');self.minsize(610,480)
        self.busy=False;self.current=None;self.last_report=None;self.closing=False;self.close_cancelled=False
        self.cancel_intent=threading.Event()
        self.port=tk.StringVar();self.status=tk.StringVar(value='No device tested. Physical acceptance unverified.')
        p=ttk.Frame(self,padding=12);p.pack(fill='x')
        ttk.Label(p,text='Explicit USB UART port:').pack(side='left')
        self.ports=ttk.Combobox(p,textvariable=self.port,state='readonly',width=25);self.ports.pack(side='left',padx=6)
        ttk.Button(p,text='Refresh ports',command=self.refresh_ports).pack(side='left')
        ttk.Label(self,text='Camera: still preview on board only. Audio: local RAM only. No cloud telemetry or automatic recording.',
                  foreground='#7a540d',wraplength=720).pack(fill='x',padx=12)
        area=ttk.Frame(self,padding=10);area.pack(fill='x')
        for i,cmd in enumerate(COMMANDS):
            state='normal' if cmd!='CANCEL' else 'disabled'
            b=ttk.Button(area,text=cmd.replace('_',' '),command=lambda c=cmd:self.start(c),state=state)
            b.grid(row=i//4,column=i%4,sticky='ew',padx=4,pady=4)
            area.columnconfigure(i%4,weight=1)
            if cmd=='CANCEL':self.cancel_button=b
            else:
                if not hasattr(self,'controls'):self.controls=[]
                self.controls.append(b)
        box=ttk.Frame(self,padding=12);box.pack(fill='both',expand=True)
        self.log=tk.Text(box,wrap='word',state='disabled');self.log.pack(fill='both',expand=True)
        foot=ttk.Frame(self,padding=12);foot.pack(fill='x')
        ttk.Button(foot,text='Export latest diagnostic report',command=self.export).pack(side='left')
        ttk.Label(foot,textvariable=self.status,wraplength=490).pack(side='right')
        self.protocol("WM_DELETE_WINDOW",self.close_requested)
        self.refresh_ports()
    def close_requested(self):
        if not self.busy:self.destroy();return
        self.closing=True;self.close_cancelled=False
        self.cancel_intent.set()
        self.status.set("Closing: requesting Cancel and waiting for the terminal response")
        self.poll_close()
    def poll_close(self):
        if not self.busy:self.destroy();return
        if self.current and not self.close_cancelled:
            self.close_cancelled=True
            try:self.current.cancel()
            except Exception as exc:self.log_line(f"Cancel outcome unverified: {exc}")
        self.after(100,self.poll_close)
    def refresh_ports(self):
        try:
            from serial.tools.list_ports import comports
            ports=[p.device for p in comports()]
        except ImportError:
            ports=[]
            messagebox.showerror('Missing dependency','Install pyserial==3.5')
        self.ports['values']=ports
        if self.port.get() not in ports:self.port.set('')
    def log_line(self,message):
        self.log.configure(state='normal');self.log.insert('end',message+'\n');self.log.see('end');self.log.configure(state='disabled')
    def start(self,command):
        if command=='CANCEL':
            self.cancel_intent.set()
            if self.current:
                try:
                    sent=self.current.cancel()
                    self.log_line('CANCEL sent; awaiting the terminal event' if sent else 'CANCEL queued until a compatible handshake; no new media will dispatch')
                except Exception as exc:self.log_line(f'Cannot cancel: {exc}')
            return
        if self.busy:return
        port=self.port.get()
        if not port:messagebox.showwarning('Select port','Choose the correct USB UART port first');return
        self.cancel_intent.clear();self.busy=True;self.ports.configure(state='disabled')
        for b in self.controls:b.configure(state='disabled')
        self.cancel_button.configure(state='normal')
        self.status.set(f'{command}: processing')
        def worker():
            records=[];error=None
            try:
                if self.cancel_intent.is_set():raise RuntimeError('Cancelled before opening the serial port; no media dispatched')
                with SerialBench(port,timeout=12) as session:
                    self.current=session
                    if self.cancel_intent.is_set():session.cancel()
                    records=session.execute(command)
            except Exception as exc:
                records=getattr(exc,"records",records);error=str(exc)
            finally:self.current=None
            self.after(0,lambda:self.finish(port,command,records,error))
        threading.Thread(target=worker,daemon=True).start()
    def finish(self,port,command,records,error):
        self.busy=False;self.ports.configure(state='readonly')
        for b in self.controls:b.configure(state='normal')
        self.cancel_button.configure(state='disabled')
        self.last_report=report(port,command,records,error)
        for record in records:self.log_line(json.dumps(record,sort_keys=True))
        if error:self.log_line(f'{command}: ERROR {error}')
        good=not error and operation_succeeded(command,records)
        self.status.set(f'{command}: {"software response passed" if good else "not verified"}; physical acceptance unverified')
    def export(self):
        if not self.last_report:messagebox.showwarning('Nothing to export','Run a bench operation first');return
        fname=f'vp3-s31-{datetime.now().strftime("%Y%m%d-%H%M%S")}.json'
        path=filedialog.asksaveasfilename(initialfile=fname,defaultextension='.json',filetypes=[('JSON','*.json')])
        if path:
            try:safe_report_write(Path(path),self.last_report)
            except FileExistsError:messagebox.showerror('Existing report','Choose a new filename')
if __name__=='__main__':BenchGUI().mainloop()
