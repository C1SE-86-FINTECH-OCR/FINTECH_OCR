"""Address comparisons with local provider stubs only."""
import pytest

from app import tax_verification


DOCUMENT = 'Lô E2, Cụm Công nghiệp TTCN Trường Xuân, Phường Tam Kỳ, Thành phố Đà Nẵng, Việt Nam'
REGISTRY = 'Lô E2, Cụm Công nghiệp - TTCN Trường Xuân, Phường Tam Kỳ, TP Đà Nẵng'
STREET = 'Số 12/3 Đường Hùng Vương, Phường Tam Kỳ, Thành phố Đà Nẵng'


@pytest.mark.parametrize('observed,registered', [
    (DOCUMENT, REGISTRY),
    (STREET, STREET.replace('Thành phố', 'TP.')),
    (STREET, STREET + ', Việt Nam'),
    (STREET, STREET.upper().replace(', ', '   ')),
    (STREET, STREET.replace('Hùng Vương', 'Hùng – Vương')),
    (STREET, STREET.replace('12/3', '12 / 3')),
])
def test_equivalent_address_spellings(observed, registered):
    assert tax_verification.compare_addresses(observed, registered) == 'match'


@pytest.mark.parametrize('observed,registered', [
    (DOCUMENT, REGISTRY.replace('E2', 'E3')),
    (STREET, STREET.replace('12/3', '12/4')),
    (STREET, STREET.replace('12/3', '12-3')),
    (STREET, STREET.replace('Hùng Vương', 'Lê Lợi')),
    (STREET, STREET.replace('Tam Kỳ', 'An Sơn')),
    (STREET, STREET.replace('Thành phố Đà Nẵng', 'Tỉnh Quảng Ngãi')),
])
def test_different_key_components_are_never_equivalent(observed, registered):
    assert tax_verification.compare_addresses(observed, registered) == 'needs_review'
    assert tax_verification.compare_addresses(observed, registered, complete=True) == 'mismatch'


@pytest.mark.parametrize('observed,registered,status', [
    (None, REGISTRY, 'unconfirmed'),
    (' , Việt Nam ', REGISTRY, 'unconfirmed'),
    ('TP Đà Nẵng', 'Thành phố Đà Nẵng', 'needs_review'),
    (STREET.replace('Số 12/3 ', ''), STREET, 'needs_review'),
    ('Số 12 Đường, Phường Tam Kỳ, TP Đà Nẵng',
     'Số 12 Đường, Phường Tam Kỳ, TP Đà Nẵng', 'needs_review'),
    (STREET.replace('Phường Tam Kỳ, ', ''), STREET, 'needs_review'),
    (STREET.replace('Tam Kỳ', '…'), STREET, 'needs_review'),
])
def test_incomplete_address_does_not_prove_equivalence(observed, registered, status):
    assert tax_verification.compare_addresses(observed, registered, complete=True) == status


def test_provider_spellings_compare_without_mutating_raw_addresses(monkeypatch):
    code = '4000439404'
    name = 'CÔNG TY TNHH NGỌC NGHĨA'
    monkeypatch.setattr(tax_verification, 'supplementary_business', lambda _code: {
        'taxCode': code, 'name': name, 'address': DOCUMENT,
    })

    def lookup(_code, _name, *, refresh=False):
        return {'status': 'found', 'source': 'VietQR', 'tax_code': code,
                'registered_name': name, 'registered_address': REGISTRY}

    report = tax_verification.verification_context({
        'seller_tax_code': code, 'seller_name': name, 'seller_address': DOCUMENT,
    }, lookup=lookup)

    rows = {row['field']: row for row in report['comparisons']}
    assert rows['address'] == {'field': 'address', 'observed': DOCUMENT,
                               'registered': REGISTRY, 'status': 'match'}
    assert rows['name']['status'] == rows['tax_code']['status'] == 'match'
    assert report['overall_comparison'] == 'match'
    assert report['source_conflicts'] == []
    assert [source['address'] for source in report['sources']] == [REGISTRY, DOCUMENT]
