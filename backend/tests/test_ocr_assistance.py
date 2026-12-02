"""Offline unit regressions for Vision target selection."""
from copy import deepcopy

import pytest

from app.ocr_assistance import assess_vision_assistance


@pytest.fixture
def retail_ocr():
    fields = {'document_type': 'bill', 'invoice_number': 'HD437593', 'seller_tax_code': None,
              'vat_rate': None, 'invoice_symbol': None, 'total_amount': 2610000}
    items = [{'line_no': 1, 'description': 'Huda cag TT', 'unit': None, 'quantity': 10,
              'unit_price': 268000, 'amount': 2680000}]
    metadata = {
        'used_pipeline': 'current', 'source_format': 'jpg',
        'field_observations': {key: {'state': 'not_observed'} for key in ('seller_tax_code', 'vat_rate', 'invoice_symbol')},
        'evidence': {'pages': [{'page': 1, 'source': 'image-ocr', 'coordinate_space': 'prepared raster pixels',
                                'raster_size': [1600, 2127]}]},
        'retail': {'items': [{'page': 1, 'line_no': 1, 'state': 'unreadable', 'cell_observations': {
            'description': {'state': 'conflict', 'source_observed': True, 'boxes': [[444, 1402, 675, 1451],
                                                                                 [444, 1451, 539, 1516]]},
            'unit': {'state': 'unreadable', 'source_observed': True, 'boxes': [[804, 1436, 944, 1501]]},
        }}]},
    }
    return fields, items, metadata


def test_select_only_local_conflict_and_unreadable_text_cells(retail_ocr):
    baseline = deepcopy(retail_ocr)
    selection = assess_vision_assistance(*retail_ocr)
    assert selection['status'] == 'candidates_available'
    assert selection['version'] == 1
    assert [(target['field'], target['evidence_state']) for target in selection['targets']] == [
        ('items[1].description', 'conflict'), ('items[1].unit', 'unreadable'),
    ]
    assert selection['targets'][0]['region']['page'] == 1
    assert selection['targets'][0]['region']['quality'] == 'position_supported'
    assert selection['insufficient_evidence'] == []
    assert retail_ocr == baseline


def test_missing_optional_tax_fields_and_verified_text_do_not_request_assistance(retail_ocr):
    fields, items, metadata = retail_ocr
    cells = metadata['retail']['items'][0]['cell_observations']
    cells['description']['state'] = 'extracted'
    cells['unit'].update(state='not_observed', source_observed=False)
    selection = assess_vision_assistance(fields, items, metadata)
    assert selection['status'] == 'no_candidates'
    assert selection['targets'] == selection['insufficient_evidence'] == []


def test_clear_einvoice_has_no_assistance_targets():
    fields = {'document_type': 'einvoice', 'invoice_number': '99959', 'seller_tax_code': '4000439404',
              'vat_rate': 8, 'total_amount': 1907712}
    for ext in ('pdf', 'png', 'xml'):
        selection = assess_vision_assistance(fields, [], {'used_pipeline': 'current', 'source_format': ext})
        assert selection['status'] == 'no_candidates' and selection['targets'] == []


@pytest.mark.parametrize('boxes', [[], [[804, 1436, 808, 1501]], [[804, 1436, 1700, 1501]],
                                  [[804, 1436, float('nan'), 1501]]])
def test_unsupported_crop_keeps_manual_review(retail_ocr, boxes):
    fields, items, metadata = retail_ocr
    cells = metadata['retail']['items'][0]['cell_observations']
    cells['description']['state'] = 'extracted'
    cells['unit']['boxes'] = boxes
    selection = assess_vision_assistance(fields, items, metadata)
    assert selection['status'] == 'insufficient_evidence'
    assert selection['targets'] == []
    assert selection['insufficient_evidence'][0]['blocker'] == 'no_usable_source_region'


def test_legacy_metadata_without_cell_evidence_is_not_assessed(retail_ocr):
    fields, items, metadata = retail_ocr
    metadata['retail']['items'][0].pop('cell_observations')
    selection = assess_vision_assistance(fields, items, metadata)
    assert selection['status'] == 'not_assessed'
    assert selection['targets'] == []
    assert 'vision_assistance' not in metadata
