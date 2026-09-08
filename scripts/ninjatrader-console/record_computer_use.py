#!/usr/bin/env python3
"""Fail-closed Computer Use capture controller with tamper-evident evidence."""
import contextlib, hashlib, hmac, json, math, os, pathlib, re, secrets, socket, tempfile, threading, time
from datetime import datetime, timezone
from nt_ui_lease import AGENT_OWNED, _windows_reparse_point
RETENTION_DAYS = 90
_MANDATORY_SESSION = object()
class RecordingError(RuntimeError):
    def __init__(self, message, evidence=None): super().__init__(message); self.evidence = evidence
def _utc(ts): return datetime.fromtimestamp(ts, timezone.utc).isoformat().replace("+00:00", "Z")
def _safe_name(value):
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_.-]{1,128}", value): raise RecordingError("invalid incident/session identifier")
    return value
def _sha(path):
    digest=hashlib.sha256()
    with open(path,"rb") as source:
        for block in iter(lambda:source.read(1024*1024),b""): digest.update(block)
    return digest.hexdigest()
def _compile_secret_patterns(secret_patterns):
    if isinstance(secret_patterns,(str,bytes)): raise RecordingError("secret detectors must be a nonempty iterable of strings")
    try: patterns=tuple(secret_patterns)
    except TypeError as exc: raise RecordingError("secret detectors must be a nonempty iterable of strings") from exc
    if not patterns: raise RecordingError("at least one secret detector is required")
    compiled=[]
    for pattern in patterns:
        if not isinstance(pattern,str): raise RecordingError("secret detectors must be strings")
        if not pattern.strip(): raise RecordingError("secret detectors must not be blank")
        try: compiled.append(re.compile(pattern,re.IGNORECASE))
        except re.error as exc: raise RecordingError("secret detector regex is invalid") from exc
    return tuple(compiled)
class ComputerUseRecorder:
    """Capture backend ``start(path)`` returns a handle with ``is_alive`` and ``stop``.

    ``session()`` is the only supported automation entry point. Direct lifecycle
    calls fail closed so callers cannot opt out of recording or safety checks.
    """
    def __init__(self, root, lease, capture_backend, secret_patterns=(), clock=time.time):
        self.patterns=_compile_secret_patterns(secret_patterns)
        self.root,self.lease,self.capture_backend=pathlib.Path(root),lease,capture_backend; self.clock=clock
        if _windows_reparse_point(self.root): raise RecordingError("evidence root must not be a Windows reparse point")
        self.root.mkdir(parents=True,exist_ok=True)
        if _windows_reparse_point(self.root) or self.root.is_symlink() or not self.root.is_dir(): raise RecordingError("evidence root must be a real directory")
        self.recordings=self.root/"recordings"
        if _windows_reparse_point(self.recordings): raise RecordingError("recordings root must not be a Windows reparse point")
        self.recordings.mkdir(exist_ok=True)
        if _windows_reparse_point(self.recordings) or self.recordings.is_symlink() or not self.recordings.is_dir(): raise RecordingError("recordings root must be a real directory")
    def _key(self):
        path=self.root/"evidence-hmac.key"
        if path.exists():
            if path.is_symlink() or not path.is_file(): raise RecordingError("evidence key is unsafe")
            return path.read_bytes()
        fd,name=tempfile.mkstemp(dir=self.root,prefix=".key-")
        try:
            key=secrets.token_bytes(32); os.write(fd,key); os.close(fd); os.chmod(name,0o600); os.replace(name,path); return key
        finally:
            try: os.close(fd)
            except OSError: pass
            if os.path.exists(name): os.unlink(name)
    def _recording_path(self, session_id):
        path=self.recordings/(session_id+".capture")
        if path.exists() or path.is_symlink() or path.parent.resolve()!=self.recordings.resolve(): raise RecordingError("recording target is unsafe or already exists")
        return path
    @staticmethod
    def _alive(handle):
        try: return handle is not None and bool(handle.is_alive())
        except Exception as exc: raise RecordingError("capture health probe failed") from exc
    @staticmethod
    def _stop_quietly(handle):
        try:
            if handle is not None: handle.stop()
        except Exception: pass
    @staticmethod
    def _require_broker(capability):
        if capability is not _MANDATORY_SESSION: raise RecordingError("mandatory Computer Use session broker required")
    def start(self, incident_id, session_id, *, _capability=None):
        self._require_broker(_capability)
        status=self.lease.status()
        if status.get("state")!=AGENT_OWNED: raise RecordingError("AGENT_OWNED lease required before recording")
        incident_id,session_id=_safe_name(incident_id),_safe_name(session_id); recording=self._recording_path(session_id)
        try: handle=self.capture_backend.start(recording)
        except Exception as exc: raise RecordingError("capture did not start") from exc
        if not self._alive(handle) or recording.is_symlink() or not recording.is_file():
            self._stop_quietly(handle); raise RecordingError("capture was not alive with a created recording before automation")
        return {"incident_id":incident_id,"session_id":session_id,"host":os.environ.get("COMPUTERNAME",socket.gethostname()),"lease_generation":status["generation"],"started_at":_utc(self.clock()),"recording":recording,"handle":handle}
    def assert_safe(self, session, *, _capability=None):
        """Fail immediately on lease takeover/generation change or dead capture."""
        self._require_broker(_capability)
        try:
            status=self.lease.status()
            if status.get("state")!=AGENT_OWNED or status.get("generation")!=session.get("lease_generation"): raise RecordingError("lease changed or human/RDP takeover detected")
            if not self._alive(session.get("handle")): raise RecordingError("capture exited before automation completed")
            return status
        except Exception as exc:
            session["safety_failed"]=True
            if isinstance(exc,RecordingError): raise
            raise RecordingError("lease safety check failed") from exc
    def _write_evidence(self,evidence):
        canonical=json.dumps(evidence,sort_keys=True,separators=(",",":")).encode(); evidence["evidence_hmac_sha256"]=hmac.new(self._key(),canonical,hashlib.sha256).hexdigest()
        out=self.root/(evidence["session_id"]+".evidence.json"); fd,name=tempfile.mkstemp(dir=self.root,prefix=".evidence-")
        try:
            os.close(fd); os.chmod(name,0o600); pathlib.Path(name).write_text(json.dumps(evidence,sort_keys=True),encoding="utf-8"); os.replace(name,out)
        finally:
            if os.path.exists(name): os.unlink(name)
        return evidence
    def finalize(self,session,artifacts=None,coverage_supplied=False, *, _capability=None):
        self._require_broker(_capability)
        recording,handle=pathlib.Path(session["recording"]),session["handle"]
        capture_ok=self._alive(handle); stop_ok=True
        try: handle.stop()
        except Exception: stop_ok=False
        file_ok=not recording.is_symlink() and recording.is_file() and recording.stat().st_size>0
        required=("metadata","logs","ocr_text")
        coverage_ok=coverage_supplied is True and isinstance(artifacts,dict) and all(isinstance(artifacts.get(group),(list,tuple)) and artifacts[group] for group in required)
        artifacts_ok=coverage_ok; count=0
        if isinstance(artifacts,dict):
            for group in required:
                values=artifacts.get(group,())
                if not isinstance(values,(list,tuple)): artifacts_ok=False; continue
                for artifact in values:
                    count+=1; path=pathlib.Path(artifact)
                    if path.is_symlink() or not path.is_file(): artifacts_ok=False; continue
                    try: text=path.read_text(encoding="utf-8",errors="replace")
                    except OSError: artifacts_ok=False; continue
                    if not text.strip(): artifacts_ok=False
                    if any(pattern.search(text) for pattern in self.patterns): artifacts_ok=False
        clean=capture_ok and stop_ok and file_ok and artifacts_ok and session.get("safety_failed") is not True
        evidence={key:value for key,value in session.items() if key not in ("recording","handle","safety_failed")}
        evidence.update(finalized_at=_utc(self.clock()),recording_sha256=_sha(recording) if file_ok else None,scrub_verdict="clean" if clean else "not_clean",scrub_coverage_supplied=coverage_ok,artifact_count=count,capture_verified=capture_ok,recording_nonempty=file_ok,capture_stopped=stop_ok,artifacts_verified=artifacts_ok)
        evidence=self._write_evidence(evidence)
        if not clean: raise RecordingError("recording or secret-scrub verification failed; evidence is not_clean",evidence)
        return evidence
    def session(self,incident_id,session_id,artifacts=None,coverage_supplied=False,owner="computer-use",heartbeat_interval=2.0):
        return MandatoryComputerUseSession(self,incident_id,session_id,artifacts,coverage_supplied,owner,heartbeat_interval)
    def prune(self,now=None):
        cutoff=(self.clock() if now is None else now)-RETENTION_DAYS*86400; removed=[]
        for directory in (self.root,self.recordings):
            if directory.is_symlink() or not directory.is_dir(): raise RecordingError("retention directory is unsafe")
            root=directory.resolve()
            for entry in directory.iterdir():
                if entry.name=="evidence-hmac.key" or entry.is_symlink() or not entry.is_file() or entry.resolve().parent!=root: continue
                if entry.stat().st_mtime<cutoff: entry.unlink(); removed.append(str(entry.relative_to(self.root)))
        return removed

class MandatoryComputerUseSession:
    """Own the complete lease/capture/scrub lifecycle for one UI automation.

    UI activity is exposed only through ``action``. The same safety assertion
    also runs on a bounded background heartbeat so takeover or capture death
    makes the session unfinishable even while an automation is idle. After
    ``finish`` writes evidence, ``evidence`` exposes its signed public verdict
    and digests, including a ``not_clean`` verdict, without exposing the HMAC key.
    """
    def __init__(self,recorder,incident_id,session_id,artifacts,coverage_supplied,owner,heartbeat_interval):
        if not isinstance(heartbeat_interval,(int,float)) or isinstance(heartbeat_interval,bool) or not math.isfinite(heartbeat_interval) or not 0.05<=heartbeat_interval<=5:
            raise RecordingError("heartbeat interval must be 0.05..5 seconds")
        self.recorder,self.lease=recorder,recorder.lease
        self.incident_id,self.session_id,self.artifacts=incident_id,session_id,artifacts
        self.coverage_supplied,self.owner,self.interval=coverage_supplied,owner,float(heartbeat_interval)
        # Public only after finalize has written evidence.  It contains the
        # signed verdict/digests but never the local HMAC key.
        self.evidence=None
        self._session=None; self._stop=threading.Event(); self._thread=None; self._thread_started=False; self._failure=None; self._finished=False
    def _remember_failure(self,exc):
        if self._failure is None: self._failure=exc
        if self._session is not None: self._session["safety_failed"]=True
    def _check(self,renew=True):
        if self._session is None or self._finished: raise RecordingError("Computer Use session is not active")
        if self._failure is not None: raise RecordingError("Computer Use heartbeat failed; refusing UI activity") from self._failure
        try:
            if renew: self.lease.heartbeat(self._session["lease_generation"])
            return self.recorder.assert_safe(self._session,_capability=_MANDATORY_SESSION)
        except Exception as exc:
            self._remember_failure(exc)
            if isinstance(exc, RecordingError): raise
            raise RecordingError("Computer Use lease safety check failed") from exc
    def _heartbeat(self):
        while not self._stop.wait(self.interval):
            try: self._check()
            except Exception as exc:
                self._remember_failure(exc); return
    def __enter__(self):
        if self._session is not None: raise RecordingError("Computer Use session cannot be reused")
        lease=self.lease.acquire(self.owner)
        try: self._session=self.recorder.start(self.incident_id,self.session_id,_capability=_MANDATORY_SESSION)
        except Exception:
            with contextlib.suppress(Exception): self.lease.release(lease["generation"])
            raise
        self._thread=threading.Thread(target=self._heartbeat,name="computer-use-safety-heartbeat",daemon=True)
        try:
            self._thread.start(); self._thread_started=True
        except Exception:
            # Thread startup is after both ownership and capture startup.  Do
            # not strand either resource when the heartbeat cannot begin.
            self._stop.set(); self.recorder._stop_quietly(self._session["handle"])
            with contextlib.suppress(Exception): self.lease.release(lease["generation"])
            raise
        return self
    def action(self,callback,*args,**kwargs):
        """Assert lease/capture safety immediately before one UI action."""
        if not callable(callback): raise RecordingError("UI action must be callable")
        self._check()
        return callback(*args,**kwargs)
    def finish(self):
        if self._finished: raise RecordingError("Computer Use session already finalized")
        if self._session is None: raise RecordingError("Computer Use session was never started")
        self._stop.set()
        if self._thread is not None and self._thread_started:
            try: self._thread.join(timeout=max(1.0,self.interval*2))
            except Exception as exc:
                failure=RecordingError("Computer Use heartbeat join failed")
                failure.__cause__=exc; self._remember_failure(failure)
            try:
                if self._thread.is_alive(): self._remember_failure(RecordingError("Computer Use heartbeat did not stop"))
            except Exception as exc:
                failure=RecordingError("Computer Use heartbeat status probe failed")
                failure.__cause__=exc; self._remember_failure(failure)
        error=None; evidence=None
        try: artifacts=self.artifacts() if callable(self.artifacts) else self.artifacts
        except Exception as exc:
            artifacts=None; self.coverage_supplied=False
            error=RecordingError("Computer Use evidence collection failed")
            error.__cause__=exc
        try:
            evidence=self.recorder.finalize(self._session,artifacts,self.coverage_supplied,_capability=_MANDATORY_SESSION)
            self.evidence=evidence
        except Exception as exc:
            if isinstance(exc,RecordingError) and exc.evidence is not None: self.evidence=exc.evidence
            if error is None or isinstance(exc,RecordingError) and exc.evidence is not None: error=exc
        try: self.lease.release(self._session["lease_generation"])
        except Exception as exc:
            if error is None: error=RecordingError("Computer Use lease release failed")
            if error.__cause__ is None: error.__cause__=exc
        self._finished=True
        if error is not None: raise error
        return evidence
    def __exit__(self,exc_type,exc_value,traceback):
        try: self.finish()
        except Exception:
            if exc_value is None: raise
        return False
