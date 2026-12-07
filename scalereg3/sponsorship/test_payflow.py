import decimal

from common.test_payflow import PayflowTestCase
from common.test_payflow import extract_payflow_checkout_fields

from .models import Order
from .models import Package
from .models import Sponsor


class PayflowSponsorshipTest(PayflowTestCase):

    @classmethod
    def setUpTestData(cls):
        cls.package = Package.objects.create(name='PK1',
                                             description='PK1 gold',
                                             price=decimal.Decimal(500),
                                             public=True)
        cls.sponsor = Sponsor.objects.create(first_name='Sponsor',
                                             last_name='Person',
                                             email='sponsor@a.com',
                                             zip_code='54321',
                                             org='Sponsor Org',
                                             package=cls.package,
                                             valid=False)

    def setUp(self):
        session = self.client.session
        session['sponsor'] = self.sponsor.id
        session.save()
        response = self.client.get('/sponsorship/payment/')
        self.assertEqual(response.status_code, 200)
        self.checkout_fields = extract_payflow_checkout_fields(response)
        self.assertEqual(self.checkout_fields.get('USER3'), 'SPONSORSHIP')
        self.payflow = self._make_payflow_simulator('/sponsorship')

    def _assert_unpaid(self):
        self.assertEqual(Order.objects.count(), 0)
        sponsor = Sponsor.objects.get(id=self.sponsor.id)
        self.assertFalse(sponsor.valid)
        self.assertFalse(hasattr(sponsor, 'order'))

    def _assert_paid(self, authcode):
        self.assertEqual(Order.objects.count(), 1)
        order = Order.objects.get(order_num=self.checkout_fields['USER1'])
        self.assertEqual(order.payflow_auth_code, authcode)
        sponsor = Sponsor.objects.get(id=self.sponsor.id)
        self.assertTrue(sponsor.valid)
        self.assertEqual(sponsor.order, order)

    def test_declined_csc_without_authcode(self):
        result = self.payflow.submit_payment(self.checkout_fields,
                                             result='114',
                                             respmsg='CSC Mismatch')

        self._assert_declined(result)

    def test_declined_avs_without_authcode(self):
        result = self.payflow.submit_payment(self.checkout_fields,
                                             result='112',
                                             respmsg='Failed AVS check')

        self._assert_declined(result)

    # Defensive check: Payflow does not send AUTHCODE on a bank decline, but
    # verify the handler still treats it as declined.
    def test_declined_nonzero_result_with_authcode(self):
        silent_post_data = self.payflow.build_silent_post_data(
            self.checkout_fields, result='12', respmsg='Declined')
        silent_post_data['AUTHCODE'] = '123456'
        result = self.payflow.submit_silent_post(silent_post_data)

        self._assert_declined(result)

    def test_result_zero_avsdeclined_without_authcode(self):
        result = self.payflow.submit_payment(self.checkout_fields,
                                             result='0',
                                             respmsg='AVSDECLINED')

        self._assert_declined(result)

    # Defensive check: even if AUTHCODE is present on an AVSDECLINED callback,
    # never mark the order paid.
    def test_result_zero_avsdeclined_with_authcode(self):
        silent_post_data = self.payflow.build_silent_post_data(
            self.checkout_fields, result='0', respmsg='AVSDECLINED')
        silent_post_data['AUTHCODE'] = '123456'
        result = self.payflow.submit_silent_post(silent_post_data)

        self._assert_declined(result)

    def test_result_zero_cscdeclined_without_authcode(self):
        result = self.payflow.submit_payment(self.checkout_fields,
                                             result='0',
                                             respmsg='CSCDECLINED')

        self._assert_declined(result)

    # Defensive check: even if AUTHCODE is present on a CSCDECLINED callback,
    # never mark the order paid.
    def test_result_zero_cscdeclined_with_authcode(self):
        silent_post_data = self.payflow.build_silent_post_data(
            self.checkout_fields, result='0', respmsg='CSCDECLINED')
        silent_post_data['AUTHCODE'] = '123456'
        result = self.payflow.submit_silent_post(silent_post_data)

        self._assert_declined(result)

    def test_declined_then_retry_approved(self):
        declined = self.payflow.submit_payment(self.checkout_fields,
                                               result='114',
                                               respmsg='CSC Mismatch')
        self._assert_declined(declined)

        approved = self.payflow.submit_payment(self.checkout_fields,
                                               result='0',
                                               respmsg='Approved',
                                               authcode='654321')
        self._assert_approved(approved, 'Sponsorship Payment Receipt')
        self._assert_paid('654321')

    def test_declined_then_failed_payment_return(self):
        result = self.payflow.submit_payment(self.checkout_fields,
                                             result='12',
                                             respmsg='Declined')
        self._assert_declined(result)

        failed_response = self.payflow.follow_failed_payment(
            self.checkout_fields)
        self.assertContains(failed_response,
                            'Sponsorship Payment Failed',
                            status_code=200)
        self._assert_unpaid()

    # Defensive check: real Payflow approvals include AUTHCODE.
    def test_approved_missing_authcode_fails_validation(self):
        silent_post_data = self.payflow.build_silent_post_data(
            self.checkout_fields)
        del silent_post_data['AUTHCODE']
        result = self.payflow.submit_silent_post(silent_post_data)

        self._assert_validation_failed(result)

    # Defensive check: real Payflow approvals include a non-empty AUTHCODE.
    def test_approved_empty_authcode_fails_validation(self):
        silent_post_data = self.payflow.build_silent_post_data(
            self.checkout_fields)
        silent_post_data['AUTHCODE'] = ''
        result = self.payflow.submit_silent_post(silent_post_data)

        self._assert_validation_failed(result)

    # Defensive check: verify missing required fields still fail validation.
    def test_approved_missing_required_fields_fails_validation(self):
        for field in ('PNREF', 'USER1', 'AMOUNT', 'NAME', 'EMAIL'):
            with self.subTest(missing_field=field):
                silent_post_data = self.payflow.build_silent_post_data(
                    self.checkout_fields,
                    result='0',
                    respmsg='Approved',
                    authcode='123456')
                del silent_post_data[field]
                result = self.payflow.submit_silent_post(silent_post_data)
                self._assert_validation_failed(result)

    # Defensive check: callbacks without RESULT or RESPMSG are not valid
    # Payflow responses and must still fail validation.
    def test_malformed_callback_missing_result_or_respmsg_fails(self):
        for field in ('RESULT', 'RESPMSG'):
            with self.subTest(missing_field=field):
                silent_post_data = self.payflow.build_silent_post_data(
                    self.checkout_fields, result='12', respmsg='Declined')
                del silent_post_data[field]
                result = self.payflow.submit_silent_post(silent_post_data)
                self._assert_validation_failed(result)

    def test_valid_approved_payment_completes_order(self):
        result = self.payflow.submit_payment(self.checkout_fields,
                                             result='0',
                                             respmsg='Approved',
                                             authcode='123456')

        self._assert_approved(result, 'Sponsorship Payment Receipt')
        self._assert_paid('123456')
