"""One real model turn through the whole chain, with one Code worker program.

The worker is started the way the launcher's proxy mode starts Desktop's workers: Anthropic's own address, the
local proxy, and the proxy's certificate. Its credential is a made-up placeholder (the proxy adds the router's key
and the router the account's), so the turn can only succeed through the router. It runs in a throwaway home and
settings folder, so nothing of anyone's is read or written and no session appears in Desktop. It is asked to
answer with one word; no tool is allowed.

A turn that succeeds proves: this worker program trusts the proxy's certificate, sends its model calls through
the proxy, and gets a real answer from the ranked accounts.

Answered: did the turn succeed, how long it took, the model that answered, how long the answer is. Never printed
or returned: a credential, a header, a body, the prompt or the answer.

usage: python3 -I -B ccd_router/canary.py WORKER_BINARY
"""

import json
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

try:
    from . import cli
except ImportError:                                   # run as a script: python3 -I -B ccd_router/canary.py
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    from ccd_router import cli

PLACEHOLDER = 'updater-placeholder-not-a-real-credential'
PROMPT = 'Reply with the single word OK.'
HANDSHAKE_SECONDS = 120
TURN_SECONDS = 240


class CanaryError(Exception):
    """The turn could not be attempted. The message never contains a secret."""


def proxy_settings():
    """What `code-router proxy-env` hands a worker, as a dict. Raises when the router's proxy is not there."""
    seen = cli.health(2.0) or {}
    info = seen.get('proxy') or {}
    if not (info.get('url') and info.get('ca')) or not os.path.isfile(info['ca']):
        raise CanaryError('the router or its local proxy is not running')
    skip = '127.0.0.1,localhost'
    return {'ANTHROPIC_BASE_URL': 'https://api.anthropic.com', 'HTTPS_PROXY': info['url'], 'HTTP_PROXY': info['url'],
            'https_proxy': info['url'], 'http_proxy': info['url'], 'NO_PROXY': skip, 'no_proxy': skip,
            'NODE_EXTRA_CA_CERTS': info['ca']}


def environment(folder):
    """A worker environment with nothing of the caller's in it and nothing of anyone's on disk."""
    home, cfg, tmp = folder / 'home', folder / 'cfg', folder / 'tmp'
    for path in (home, cfg, tmp):
        path.mkdir(mode=0o700, parents=True)
    env = {'PATH': '/usr/bin:/bin', 'HOME': str(home), 'CLAUDE_CONFIG_DIR': str(cfg), 'TMPDIR': str(tmp),
           'LANG': 'C.UTF-8', 'TERM': 'dumb', 'IS_SANDBOX': '1',
           'CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC': '1', 'DISABLE_AUTOUPDATER': '1', 'DISABLE_ERROR_REPORTING': '1',
           'DISABLE_TELEMETRY': '1', 'CLAUDE_CODE_DISABLE_TERMINAL_TITLE': '1', 'ANTHROPIC_AUTH_TOKEN': PLACEHOLDER}
    env.update(proxy_settings())
    return env


def host_answer(request):
    """What a host answers the worker's control requests; no tool is ever allowed in this turn."""
    kind = request.get('subtype')
    if kind == 'can_use_tool':
        return {'behavior': 'deny', 'message': 'Tool use is not allowed in this run.'}
    if kind == 'hook_callback':
        return {'continue': True}
    if kind == 'initialize':
        return {'commands': request.get('commands') or [], 'output_style': request.get('output_style') or 'default'}
    return {}


def turn(binary, folder, model=None, prompt=PROMPT):
    """Start the worker, shake hands the way Desktop does, and take one turn. Returns a report."""
    binary = Path(binary)
    if not binary.is_file() or not os.access(binary, os.X_OK):
        raise CanaryError('%s is not an executable worker program' % binary)
    argv = [str(binary), '--output-format', 'stream-json', '--input-format', 'stream-json', '--verbose', '--await-initialize']
    if model:
        argv += ['--model', model]
    state = {'handshake': threading.Event(), 'texts': [], 'result': None}
    started = time.time()
    with open(folder / 'stderr', 'wb') as errors:
        proc = subprocess.Popen(argv, cwd=str(folder / 'tmp'), env=environment(folder), stdin=subprocess.PIPE,
                                stdout=subprocess.PIPE, stderr=errors, start_new_session=True)

        def send(obj):
            proc.stdin.write((json.dumps(obj) + '\n').encode())
            proc.stdin.flush()

        def read():
            for raw in proc.stdout:
                try:
                    item = json.loads(raw)
                except ValueError:
                    continue
                kind = item.get('type')
                if kind == 'control_response' and item.get('response', {}).get('request_id') == 'canary-init':
                    state['handshake'].set()
                elif kind == 'control_request':
                    request = item.get('request') or {}
                    send({'type': 'control_response', 'response': {
                        'subtype': 'success', 'request_id': item.get('request_id'), 'response': host_answer(request)}})
                elif kind == 'assistant':
                    for block in (item.get('message') or {}).get('content') or []:
                        if isinstance(block, dict) and block.get('type') == 'text' and block.get('text'):
                            state['texts'].append(str(block['text']))
                elif kind == 'result':
                    state['result'] = item

        threading.Thread(target=read, daemon=True).start()
        try:
            send({'type': 'control_request', 'request_id': 'canary-init', 'request': {'subtype': 'initialize'}})
            if state['handshake'].wait(HANDSHAKE_SECONDS):
                send({'type': 'user', 'message': {'role': 'user', 'content': prompt}, 'parent_tool_use_id': None})
                while state['result'] is None and time.time() - started < HANDSHAKE_SECONDS + TURN_SECONDS:
                    if proc.poll() is not None:
                        break
                    time.sleep(0.5)
        except OSError:
            pass                                     # the worker closed its input: the report says what happened
        finally:
            for stream in (proc.stdin, proc.stdout):
                try:
                    stream.close()
                except OSError:
                    pass
            try:
                proc.wait(30)
            except subprocess.TimeoutExpired:
                os.killpg(proc.pid, signal.SIGTERM)
                try:
                    proc.wait(10)
                except subprocess.TimeoutExpired:
                    os.killpg(proc.pid, signal.SIGKILL)
                    proc.wait(10)
    result = state['result'] or {}
    return {'handshake': state['handshake'].is_set(), 'finished': state['result'] is not None,
            'subtype': result.get('subtype'), 'is_error': bool(result.get('is_error')), 'model': result.get('model'),
            'answer_characters': len(' '.join(state['texts']).strip()), 'seconds': round(time.time() - started, 1)}


def problems_of(report):
    failed = []
    if not report['handshake']:
        failed.append('the worker did not answer the start handshake')
    if report['handshake'] and not report['finished']:
        failed.append('the worker did not finish the turn')
    if report['finished'] and (report['is_error'] or not report['answer_characters']):
        failed.append('the turn ended with an error')
    return failed


def run(binary, model=None):
    """(ok, report). One turn with `binary`; ok only when the worker answered."""
    with tempfile.TemporaryDirectory(prefix='ccd-canary-') as name:
        try:
            report = turn(binary, Path(name), model)
        except CanaryError as error:
            return False, {'problem': str(error)}
    report['problems'] = problems_of(report)
    return not report['problems'], report
