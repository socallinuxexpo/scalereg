from dataclasses import dataclass
from enum import Enum
from html.parser import HTMLParser
from typing import Optional

from django.http import HttpResponse
from django.test import SimpleTestCase
from django.test import TestCase
from django.test import override_settings

TEST_PAYFLOW_URL = 'https://payflow.example.test/'

DEFAULT_BILLING_INFO = {
    'NAME': 'First Last',
    'ADDRESS': '123 Main St',
    'CITY': 'Anytown',
    'STATE': 'CA',
    'ZIP': '12345',
    'COUNTRY': 'USA',
    'PHONE': '555-555-5555',
    'EMAIL': 'a@a.com',
}


class PayflowOutcome(Enum):
    APPROVED = 'approved'
    DECLINED = 'declined'
    SYSTEM_ADMIN_ERROR = 'system_admin_error'


@dataclass
class PayflowResult:
    outcome: PayflowOutcome
    silent_post_response: HttpResponse
    return_response: Optional[HttpResponse] = None
    can_retry: bool = False


class _PayflowFormParser(HTMLParser):
    """Extract form inputs from the checkout form posting to Payflow."""

    def __init__(self, target_action):
        super().__init__()
        self._target_action = target_action
        self._in_target_form = False
        self.found_form = False
        self.fields = {}

    def handle_starttag(self, tag, attrs):
        attr_map = dict(attrs)
        if tag == 'form' and attr_map.get('action') == self._target_action:
            self._in_target_form = True
            self.found_form = True
        elif self._in_target_form and tag == 'input':
            name = attr_map.get('name')
            if name and name != 'csrfmiddlewaretoken':
                self.fields[name] = attr_map.get('value', '')

    def handle_endtag(self, tag):
        if tag == 'form' and self._in_target_form:
            self._in_target_form = False


def extract_payflow_checkout_fields(response, payflow_url=TEST_PAYFLOW_URL):
    parser = _PayflowFormParser(payflow_url)
    parser.feed(response.content.decode('utf-8'))
    if not parser.found_form:
        raise AssertionError(
            f'Checkout form for {payflow_url!r} not found in response')
    return parser.fields


class PayflowSimulator:
    """Minimal simulator for Payflow Hosted Checkout + Silent Post.

    Models only the callback contract relevant to Force Silent Post
    Confirmation:
    - Takes checkout fields rendered by scalereg (AMOUNT, USER1, USER2, USER3).
    - Sends a Silent Post callback to scalereg's sale endpoint.
    - Treats any non-200 Silent Post response as a communication error telling
      the customer to contact their system administrator.
    - When the callback returns HTTP 200, posts approved transactions to
      finish_payment, or reports a declined transaction with retry available.
    """

    def __init__(self, client, *, silent_post_url, return_url, failed_url):
        self.client = client
        self.silent_post_url = silent_post_url
        self.return_url = return_url
        self.failed_url = failed_url

    def build_silent_post_data(self,
                               checkout_fields,
                               *,
                               result='0',
                               respmsg=None,
                               authcode=None):
        if respmsg is None:
            if result != '0':
                raise ValueError(
                    'respmsg must be provided for nonzero Payflow RESULT')
            respmsg = 'Approved'
        elif result != '0' and respmsg == 'Approved':
            raise ValueError(
                'Payflow only returns RESPMSG=Approved when RESULT=0')

        is_approved = result == '0' and respmsg == 'Approved'
        if is_approved:
            if authcode is None:
                authcode = '123456'
        elif authcode is not None:
            raise ValueError(
                'Payflow only returns AUTHCODE for approved payments')

        silent_post_data = dict(DEFAULT_BILLING_INFO)
        for key in ('AMOUNT', 'USER1', 'USER2', 'USER3'):
            if key in checkout_fields:
                silent_post_data[key] = checkout_fields[key]

        silent_post_data['PNREF'] = 'A1B2C3D4E5F6'
        silent_post_data['RESULT'] = result
        silent_post_data['RESPMSG'] = respmsg
        if is_approved:
            silent_post_data['AUTHCODE'] = authcode
        return silent_post_data

    def submit_silent_post(self, silent_post_data):
        silent_post_response = self.client.post(self.silent_post_url,
                                                silent_post_data)

        if silent_post_response.status_code != 200:
            return PayflowResult(
                outcome=PayflowOutcome.SYSTEM_ADMIN_ERROR,
                silent_post_response=silent_post_response,
                can_retry=False,
            )

        is_approved = (silent_post_data.get('RESULT') == '0'
                       and silent_post_data.get('RESPMSG') == 'Approved')
        if is_approved:
            return_data = {
                'NAME': silent_post_data.get('NAME', ''),
                'EMAIL': silent_post_data.get('EMAIL', ''),
                'AMOUNT': silent_post_data.get('AMOUNT', ''),
                'USER1': silent_post_data.get('USER1', ''),
            }
            if 'USER3' in silent_post_data:
                return_data['USER3'] = silent_post_data['USER3']
            return_response = self.client.post(self.return_url, return_data)
            return PayflowResult(
                outcome=PayflowOutcome.APPROVED,
                silent_post_response=silent_post_response,
                return_response=return_response,
                can_retry=False,
            )

        return PayflowResult(
            outcome=PayflowOutcome.DECLINED,
            silent_post_response=silent_post_response,
            return_response=None,
            can_retry=True,
        )

    def submit_payment(self,
                       checkout_fields,
                       *,
                       result='0',
                       respmsg=None,
                       authcode=None):
        silent_post_data = self.build_silent_post_data(checkout_fields,
                                                       result=result,
                                                       respmsg=respmsg,
                                                       authcode=authcode)
        return self.submit_silent_post(silent_post_data)

    def follow_failed_payment(self,
                              checkout_fields,
                              payflow_url=TEST_PAYFLOW_URL):
        post_data = {}
        if 'USER3' in checkout_fields:
            post_data['USER3'] = checkout_fields['USER3']
        return self.client.post(self.failed_url,
                                post_data,
                                HTTP_REFERER=payflow_url)


@override_settings(SCALEREG_PAYFLOW_URL=TEST_PAYFLOW_URL)
class PayflowTestCase(TestCase):

    def _make_payflow_simulator(self, url_prefix):
        return PayflowSimulator(
            self.client,
            silent_post_url=f'{url_prefix}/sale/',
            return_url=f'{url_prefix}/finish_payment/',
            failed_url=f'{url_prefix}/failed_payment/',
        )

    def _assert_unpaid(self):
        raise NotImplementedError

    def _assert_declined(self, result):
        self.assertEqual(result.silent_post_response.status_code, 200,
                         result.silent_post_response.content.decode('utf-8'))
        self.assertEqual(result.outcome, PayflowOutcome.DECLINED)
        self.assertTrue(result.can_retry)
        self._assert_unpaid()

    def _assert_validation_failed(self, result):
        self.assertEqual(result.silent_post_response.status_code, 500)
        self.assertEqual(result.outcome, PayflowOutcome.SYSTEM_ADMIN_ERROR)
        self._assert_unpaid()

    def _assert_approved(self, result, receipt_text):
        self.assertContains(result.silent_post_response,
                            'success',
                            status_code=200)
        self.assertEqual(result.outcome, PayflowOutcome.APPROVED)
        self.assertContains(result.return_response,
                            receipt_text,
                            status_code=200)


class PayflowSimulatorTest(SimpleTestCase):

    def setUp(self):
        self.simulator = PayflowSimulator(
            self.client,
            silent_post_url='/sale/',
            return_url='/finish/',
            failed_url='/failed/',
        )
        self.checkout_fields = {
            'AMOUNT': '10.00',
            'USER1': 'ORDER12345',
            'USER2': 'N',
        }

    def test_approved_defaults_include_authcode(self):
        data = self.simulator.build_silent_post_data(self.checkout_fields)
        self.assertEqual(data['RESULT'], '0')
        self.assertEqual(data['RESPMSG'], 'Approved')
        self.assertEqual(data['AUTHCODE'], '123456')

    def test_declined_defaults_omit_authcode(self):
        data = self.simulator.build_silent_post_data(self.checkout_fields,
                                                     result='12',
                                                     respmsg='Declined')
        self.assertEqual(data['RESULT'], '12')
        self.assertEqual(data['RESPMSG'], 'Declined')
        self.assertNotIn('AUTHCODE', data)

    def test_nonzero_result_requires_respmsg(self):
        with self.assertRaises(ValueError):
            self.simulator.build_silent_post_data(self.checkout_fields,
                                                  result='12')

    def test_nonzero_result_rejects_approved_respmsg(self):
        with self.assertRaises(ValueError):
            self.simulator.build_silent_post_data(self.checkout_fields,
                                                  result='12',
                                                  respmsg='Approved')

    def test_declined_rejects_authcode(self):
        with self.assertRaises(ValueError):
            self.simulator.build_silent_post_data(self.checkout_fields,
                                                  result='12',
                                                  respmsg='Declined',
                                                  authcode='123456')
        with self.assertRaises(ValueError):
            self.simulator.build_silent_post_data(self.checkout_fields,
                                                  result='0',
                                                  respmsg='AVSDECLINED',
                                                  authcode='123456')
