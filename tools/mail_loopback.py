"""Small in-memory SMTP/IMAP peers for local protocol acceptance, never a relay."""
import base64
import re
import shlex
import socketserver
import threading
from collections import defaultdict
from contextlib import contextmanager


class MailState:
    def __init__(self):
        self.boxes=defaultdict(list);self.lock=threading.Lock();self.fail_next='';self.readonly=True

    def deliver(self,targets,raw):
        with self.lock:
            for target in targets:self.boxes[target.lower()].append(raw)


class SMTP(socketserver.StreamRequestHandler):
    def handle(self):
        self.connection.settimeout(10);self.wfile.write(b'220 loopback.test SMTP\r\n');targets=[]
        while line:=self.rfile.readline():
            command=line.decode('utf-8','replace').strip();verb=command.split(' ',1)[0].upper()
            state=self.server.state
            if verb in {'EHLO','HELO'}:answer=b'250-loopback.test\r\n250-AUTH PLAIN\r\n250 SIZE 33554432\r\n'
            elif verb=='AUTH':
                try:
                    credentials=base64.b64decode(command.split()[-1]).split(b'\x00')
                    valid=credentials[-1]==b'local-only'
                except (ValueError,IndexError):valid=False
                answer=b'235 Authenticated\r\n' if valid else b'535 Invalid test credentials\r\n'
            elif verb=='MAIL':targets=[];answer=b'250 Sender OK\r\n'
            elif verb=='RCPT':
                if state.fail_next=='rcpt550':state.fail_next='';answer=b'550 Test rejection\r\n'
                else:
                    targets.append(re.search(r'<([^<>]+)>',command)[1]);answer=b'250 Recipient OK\r\n'
            elif verb=='DATA':
                if state.fail_next=='data451':state.fail_next='';self.wfile.write(b'451 Try later\r\n');continue
                self.wfile.write(b'354 End with dot\r\n');parts=[]
                while (part:=self.rfile.readline()) not in (b'.\r\n',b''):
                    parts.append(part[1:] if part.startswith(b'..') else part)
                state.deliver(targets,b''.join(parts));targets=[]
                if state.fail_next=='drop_after_data':state.fail_next='';return
                answer=b'250 Accepted\r\n'
            elif verb=='QUIT':self.wfile.write(b'221 Goodbye\r\n');return
            else:answer=b'250 OK\r\n'
            self.wfile.write(answer)


class IMAP(socketserver.StreamRequestHandler):
    def handle(self):
        self.connection.settimeout(10);self.wfile.write(b'* OK Local acceptance mailbox\r\n');mailbox=''
        while raw:=self.rfile.readline():
            parts=shlex.split(raw.decode('ascii').strip());tag,verb=parts[0],parts[1].upper();state=self.server.state
            def write(text):self.wfile.write(text.encode('ascii'))
            if verb=='CAPABILITY':write('* CAPABILITY IMAP4rev1 UIDPLUS\r\n')
            elif verb=='LOGIN':
                if parts[3]!='local-only':write(tag+' NO Authentication failed\r\n');continue
                mailbox=parts[2].lower()
            elif verb in {'EXAMINE','SELECT'}:
                state.readonly=state.readonly and verb=='EXAMINE'
                size=len(state.boxes[mailbox]);write(f'* {size} EXISTS\r\n* FLAGS (\\Seen)\r\n* OK [UIDVALIDITY 1] Valid\r\n* OK [UIDNEXT {size+1}] Next\r\n')
            elif verb=='UID' and parts[2].upper()=='SEARCH':
                start=1
                if len(parts)>4 and parts[3].upper()=='UID':start=int(parts[4].split(':')[0])
                write('* SEARCH '+' '.join(str(uid) for uid in range(start,len(state.boxes[mailbox])+1))+'\r\n')
            elif verb=='UID' and parts[2].upper()=='FETCH':
                uid=int(parts[3]);data=state.boxes[mailbox][uid-1]
                write(f'* {uid} FETCH (UID {uid} BODY[] {{{len(data)}}}\r\n');self.wfile.write(data);write(')\r\n')
            elif verb=='LOGOUT':write('* BYE Done\r\n'+tag+' OK Logout\r\n');return
            elif verb in {'STORE','EXPUNGE','APPEND','DELETE'}:
                state.readonly=False;write(tag+' NO Mutations forbidden\r\n');continue
            write(tag+' OK '+verb+' completed\r\n')


class Server(socketserver.ThreadingTCPServer):
    allow_reuse_address=True
    daemon_threads=True


@contextmanager
def servers():
    state=MailState();listeners=[];threads=[]
    try:
        for handler in (SMTP,IMAP):
            listener=Server(('127.0.0.1',0),handler);listener.state=state;listeners.append(listener)
            thread=threading.Thread(target=listener.serve_forever,kwargs={'poll_interval':0.05},daemon=True)
            thread.start();threads.append(thread)
        yield state,listeners[0].server_address[1],listeners[1].server_address[1]
    finally:
        for listener in listeners:listener.shutdown();listener.server_close()
        for thread in threads:thread.join(2)
