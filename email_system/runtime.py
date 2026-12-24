"""Framework-independent configuration and task-local database ownership."""
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from types import SimpleNamespace
import logging

import click
from werkzeug.local import LocalProxy

_scope = ContextVar('mailpilot_runtime_scope', default=None)


def active_scope():
    scope = _scope.get()
    if scope is None:
        raise RuntimeError('No MailPilot execution context')
    return scope


current_runtime = LocalProxy(lambda: active_scope().runtime)
g = LocalProxy(lambda: active_scope().resources)


class Resources(dict):
    def __getattr__(self, name):
        try:
            return self[name]
        except KeyError:
            raise AttributeError(name) from None

    def __setattr__(self, name, value):
        self[name] = value


def has_context():
    return _scope.get() is not None


class ServiceRuntime:
    def __init__(self, instance_path=None):
        self.root_path = str(Path(__file__).resolve().parent)
        self.instance_path = str(instance_path or Path(self.root_path).parent / 'instance')
        self.config = {}
        self.extensions = {}
        self.logger = logging.getLogger('email_system')
        self.cli = click.Group()

    @contextmanager
    def context(self, http=None):
        scope = SimpleNamespace(runtime=self, resources=Resources(), http=http)
        token = _scope.set(scope)
        try:
            yield self
        finally:
            database = scope.resources.pop('db', None)
            if database is not None:
                database.close()
            _scope.reset(token)
