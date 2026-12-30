"""Items switched off or deleted stay findable, can be put back, and do not block their name."""
import importlib.util
from pathlib import Path
import sys
import types

from flask import Flask
from flask_sqlalchemy import SQLAlchemy
import pytest
from sqlalchemy import Boolean, Column, Float, ForeignKey, Integer, String
from sqlalchemy.orm import relationship

ROOT = Path(__file__).parents[1]


@pytest.fixture
def menu(monkeypatch):
    db = SQLAlchemy()

    class ExtraServiceCategory(db.Model):
        id = Column(Integer, primary_key=True)
        vendor_id = Column(Integer)
        name = Column(String)
        description = Column(String)
        is_active = Column(Boolean, default=True)
        menus = relationship('ExtraServiceMenu', back_populates='category')

    class ExtraServiceMenu(db.Model):
        id = Column(Integer, primary_key=True)
        category_id = Column(Integer, ForeignKey(ExtraServiceCategory.id))
        name = Column(String)
        price = Column(Float)
        description = Column(String)
        is_active = Column(Boolean, default=True)
        stock_quantity = Column(Integer)
        stock_unit = Column(String)
        low_stock_threshold = Column(Integer)
        category = relationship(ExtraServiceCategory, back_populates='menus')
        images = relationship('ExtraServiceMenuImage')

    class ExtraServiceMenuImage(db.Model):
        id = Column(Integer, primary_key=True)
        menu_id = Column(Integer, ForeignKey(ExtraServiceMenu.id))
        image_url = Column(String)
        public_id = Column(String)

    class Amenity(db.Model):
        id = Column(Integer, primary_key=True)
        vendor_id = Column(Integer)
        name = Column(String)
        available = Column(Boolean)

    def fake(name, **attrs):
        module = types.ModuleType(name)
        module.__dict__.update(attrs)
        monkeypatch.setitem(sys.modules, name, module)
        return module

    def load(name, path):
        spec = importlib.util.spec_from_file_location(name, ROOT / path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    for package in ('app', 'app.extension', 'app.models'):
        fake(package, __path__=[])
    fv = load('form_validation_under_test', 'app/services/form_validation.py')
    fake('app.services', __path__=[], form_validation=fv, menu_photos=types.SimpleNamespace())
    fake('app.extension.extensions', db=db)
    notes = []
    fake('app.services.staff_activity', describe=lambda action, **details: notes.append((action, details)))
    fake('app.models.extraServiceCategory', ExtraServiceCategory=ExtraServiceCategory)
    fake('app.models.extraServiceMenu', ExtraServiceMenu=ExtraServiceMenu)
    fake('app.models.extraServiceMenuImage', ExtraServiceMenuImage=ExtraServiceMenuImage)
    fake('app.models.amenity', Amenity=Amenity)
    fake('app.services.cloudinary_services', CloudinaryMenuImageService=None)
    service = load('extra_service_under_test', 'app/services/extra_service_service.py').ExtraServiceService
    service.notes = notes

    app = Flask(__name__)
    app.config['SQLALCHEMY_DATABASE_URI'] = 'sqlite://'
    db.init_app(app)
    with app.app_context():
        db.create_all()
        db.session.add(ExtraServiceCategory(id=1, vendor_id=7, name='Beverages'))
        db.session.commit()
        yield service


def add(service, name):
    body, status = service.create_menu_item(7, 1, {'name': name, 'price': '20', 'stock_quantity': '24'})
    assert status == 201, body
    return body['menu_item']['id']


def names(service, key='menus'):
    body, status = service.get_categories_with_menus(7, include_hidden=True)
    assert status == 200
    return [item['name'] for item in body['categories'][0][key]]


def test_adding_an_item_keeps_the_others(menu):
    add(menu, 'Nimbus')
    add(menu, 'Sprite')
    assert names(menu) == ['Nimbus', 'Sprite']
    assert names(menu, 'hidden_menus') == []


@pytest.mark.parametrize('hide', ['switch off', 'delete'])
def test_hidden_item_is_listed_apart_and_comes_back_with_its_stock(menu, hide):
    nimbus = add(menu, 'Nimbus')
    add(menu, 'Sprite')
    if hide == 'delete':
        menu.delete_menu_item(7, 1, nimbus)
    else:
        menu.update_menu_item_status(7, 1, nimbus, False)
    assert names(menu) == ['Sprite']
    assert names(menu, 'hidden_menus') == ['Nimbus']
    # Ordering screens do not ask for hidden items and never get them.
    assert 'hidden_menus' not in menu.get_categories_with_menus(7)[0]['categories'][0]

    assert menu.update_menu_item_status(7, 1, nimbus, True)[1] == 200
    assert names(menu) == ['Nimbus', 'Sprite']
    assert menu.get_categories_with_menus(7)[0]['categories'][0]['menus'][0]['stock_quantity'] == 24


def test_a_hidden_name_can_be_added_again_but_not_twice(menu):
    old = add(menu, 'Nimbus')
    menu.delete_menu_item(7, 1, old)
    add(menu, 'Nimbus')
    assert menu.create_menu_item(7, 1, {'name': 'nimbus', 'price': '20'})[1] == 400
    assert menu.update_menu_item_status(7, 1, old, True)[1] == 409
    assert names(menu) == ['Nimbus']


def test_every_menu_change_says_what_was_changed(menu):
    nimbus = add(menu, 'Nimbus')
    menu.update_menu_inventory(7, 1, nimbus, {'mode': 'increment', 'quantity': 6})
    menu.update_menu_item(7, 1, nimbus, {'price': '25', 'name': 'Nimbus'})
    menu.update_menu_item_status(7, 1, nimbus, False)
    menu.update_menu_item_status(7, 1, nimbus, True)
    menu.delete_menu_item(7, 1, nimbus)
    assert menu.notes == [
        ('menu.added', {'item': 'Nimbus', 'price': 20.0, 'stock': 24}),
        ('menu.stock_changed', {'item': 'Nimbus', 'from': 24, 'to': 30}),
        ('menu.edited', {'item': 'Nimbus', 'change': 'price 20.0 → 25.0'}),
        ('menu.hidden', {'item': 'Nimbus', 'stock': 30}),
        ('menu.shown', {'item': 'Nimbus', 'stock': 30}),
        ('menu.deleted', {'item': 'Nimbus', 'stock': 30}),
    ]
