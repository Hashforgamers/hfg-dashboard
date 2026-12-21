"""Edit Console tells the PC's kiosk about a new name (and only about a new name)."""
import ast
import sys
import time
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import MagicMock

import pytest
from flask import Flask, current_app, jsonify, request

ROOT = Path(__file__).parents[1]


@pytest.fixture
def edit(monkeypatch):
    console = SimpleNamespace(id=7, vendor_id=1, console_type='pc', brand='x', model_number='PC 1',
                              hardware_specifications=SimpleNamespace(screen_size_inches=None), maintenance_status=None)
    tree = ast.parse((ROOT / 'app/routes.py').read_text())
    node = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == 'update_console')
    node.decorator_list = []
    model = MagicMock()
    model.query.options.return_value.filter.return_value.first.return_value = console
    scope = dict(Console=model, db=MagicMock(), request=request, jsonify=jsonify, current_app=current_app, time=time,
                 joinedload=MagicMock(), HardwareSpecification=MagicMock(), text=str,
                 ConsoleService=MagicMock(**{'normalize_hardware_spec.return_value': {}}),
                 _invalidate_vendor_caches=MagicMock())
    exec(compile(ast.Module(body=[node], type_ignores=[]), 'app/routes.py', 'exec'), scope)
    remote = MagicMock()
    services = ModuleType('app.services')
    services.pc_remote = remote
    monkeypatch.setitem(sys.modules, 'app', ModuleType('app'))
    monkeypatch.setitem(sys.modules, 'app.services', services)
    app = Flask(__name__)
    app.add_url_rule('/edit/<int:vendor_id>', view_func=scope['update_console'], methods=['PUT'])

    def save(**details):
        return app.test_client().put('/edit/1', json={'consoleId': 7, 'consoleDetails': details})
    return SimpleNamespace(save=save, console=console, notice=remote.announce_rename)


def test_new_name_is_announced(edit):
    assert edit.save(name=' PC 10 ', brand='x').status_code == 200
    assert edit.console.model_number == 'PC 10'
    edit.notice.assert_called_once_with(1, 7, 'PC 10')


def test_other_edits_stay_quiet(edit):
    assert edit.save(name='PC 1', brand='y').status_code == 200
    edit.notice.assert_not_called()


def test_failed_notice_does_not_fail_the_save(edit):
    edit.notice.side_effect = RuntimeError('socket down')
    assert edit.save(name='PC 10').status_code == 200
