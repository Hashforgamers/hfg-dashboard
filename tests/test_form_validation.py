"""Server-side form checks (app/services/form_validation.py), same rules as hash-dashboard lib/validation.ts."""
from decimal import Decimal

import pytest

from app.services import form_validation as fv


@pytest.mark.parametrize('raw', ['9812345678', '+919812345678', '+91 98123 45678', '919812345678', '09812345678', '98123-45678'])
def test_indian_mobile_normalises(raw):
    assert fv.indian_mobile(raw) == '9812345678'


@pytest.mark.parametrize('raw', ['98547586558998555', '12345', '5876543210', '1234567890', '9876543210',
                                 '9999999999', 'call me', '+1 415 555 0100', '98123456789'])
def test_indian_mobile_rejects_junk(raw):
    with pytest.raises(fv.FieldInvalid, match='10-digit Indian mobile'):
        fv.indian_mobile(raw)


def test_blank_and_required():
    assert fv.indian_mobile('  ') is None and fv.email('') is None and fv.name(None, required=False) is None
    with pytest.raises(fv.FieldInvalid, match='Phone is required'):
        fv.indian_mobile('', required=True)


def test_landline_allowed_only_where_asked():
    assert fv.phone_or_landline('011 2345 6789') == '011 2345 6789'
    assert fv.phone_or_landline('+91 98123 45678') == '9812345678'
    with pytest.raises(fv.FieldInvalid):
        fv.phone_or_landline('12345')


def test_email_and_website():
    assert fv.email(' Owner@Cafe.IN ') == 'owner@cafe.in'
    for bad in ['owner', 'owner@cafe', 'a b@c.com']:
        with pytest.raises(fv.FieldInvalid):
            fv.email(bad)
    assert fv.website('vortex.in') == 'vortex.in'
    with pytest.raises(fv.FieldInvalid):
        fv.website('not a site')


@pytest.mark.parametrize('raw,message', [('12345', 'must contain letters'), ('a', 'at least 2'),
                                          ('aaaaaaaa', 'junk'), ('<b>Hi</b>', 'not allowed'), ('x' * 61, 'at most 60')])
def test_names(raw, message):
    with pytest.raises(fv.FieldInvalid, match=message):
        fv.name(raw)
    assert fv.name('  Aarav   Mehta ') == 'Aarav Mehta'


def test_money_and_whole_numbers():
    assert fv.money('99.50') == Decimal('99.50') and fv.money(0) == Decimal('0')
    for bad, msg in [(-1, 'negative'), ('1.234', '2 decimals'), ('abc', 'number'), (True, 'number'),
                     ('100001', 'at most'), ('NaN', 'number')]:
        with pytest.raises(fv.FieldInvalid, match=msg):
            fv.money(bad)
    with pytest.raises(fv.FieldInvalid, match='more than 0'):
        fv.money(0, allow_zero=False)
    assert fv.whole('30', minimum=1, maximum=3650) == 30 and fv.whole(2.0) == 2
    for bad in [1.5, '1.5', True, -1]:
        with pytest.raises(fv.FieldInvalid):
            fv.whole(bad, minimum=0)
