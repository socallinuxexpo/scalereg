import decimal

from django.core import mail
from django.test import override_settings

from common.test_payflow import PayflowTestCase
from common.test_payflow import extract_payflow_checkout_fields

from .models import Attendee
from .models import Order
from .models import Ticket
from .models import Upgrade


@override_settings(SCALEREG_SEND_MAIL=True)
class PayflowRegistrationTest(PayflowTestCase):

    @classmethod
    def setUpTestData(cls):
        cls.ticket = Ticket.objects.create(name='T1',
                                           description='T1 full',
                                           ticket_type='full',
                                           price=decimal.Decimal(10),
                                           public=True,
                                           cash=False,
                                           upgradable=False)
        cls.attendee = Attendee.objects.create(first_name='First',
                                               last_name='Last',
                                               email='a@a.com',
                                               zip_code='12345',
                                               badge_type=cls.ticket)

    def setUp(self):
        session = self.client.session
        session['payment'] = [self.attendee.id]
        session.save()
        response = self.client.post('/reg23/payment/')
        self.assertEqual(response.status_code, 200)
        self.checkout_fields = extract_payflow_checkout_fields(response)
        self.payflow = self._make_payflow_simulator('/reg23')

    def _assert_unpaid(self):
        self.assertEqual(Order.objects.count(), 0)
        attendee = Attendee.objects.get(id=self.attendee.id)
        self.assertFalse(attendee.valid)
        self.assertIsNone(attendee.order)
        self.assertEqual(len(mail.outbox), 0)

    def _assert_paid(self, authcode):
        self.assertEqual(Order.objects.count(), 1)
        order = Order.objects.get(order_num=self.checkout_fields['USER1'])
        self.assertEqual(order.payflow_auth_code, authcode)
        attendee = Attendee.objects.get(id=self.attendee.id)
        self.assertTrue(attendee.valid)
        self.assertEqual(attendee.order, order)
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, ['a@a.com'])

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

    def test_declined_generic_without_authcode(self):
        result = self.payflow.submit_payment(self.checkout_fields,
                                             result='12',
                                             respmsg='Declined')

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
        self._assert_approved(approved, 'Registration Payment Receipt')
        self._assert_paid('654321')

    def test_declined_then_failed_payment_return(self):
        result = self.payflow.submit_payment(self.checkout_fields,
                                             result='12',
                                             respmsg='Declined')
        self._assert_declined(result)

        failed_response = self.payflow.follow_failed_payment(
            self.checkout_fields)
        self.assertContains(failed_response,
                            'Your transaction has been aborted',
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
        for field in ('PNREF', 'USER1', 'USER2', 'AMOUNT', 'NAME', 'EMAIL'):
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

        self._assert_approved(result, 'Registration Payment Receipt')
        self._assert_paid('123456')


@override_settings(SCALEREG_SEND_MAIL=True)
class PayflowUpgradeTest(PayflowTestCase):

    @classmethod
    def setUpTestData(cls):
        cls.ticket1 = Ticket.objects.create(name='T1',
                                            description='T1 Ticket',
                                            ticket_type='full',
                                            price=decimal.Decimal(10),
                                            public=True,
                                            cash=False,
                                            upgradable=True)
        cls.ticket2 = Ticket.objects.create(name='T2',
                                            description='T2 Ticket',
                                            ticket_type='full',
                                            price=decimal.Decimal(30),
                                            public=True,
                                            cash=False,
                                            upgradable=True)
        cls.old_order = Order.objects.create(order_num='ORDER12345',
                                             valid=True,
                                             name='Foo Bar',
                                             email='foo@a.com',
                                             amount=10,
                                             payment_type='payflow')
        cls.attendee = Attendee.objects.create(badge_type=cls.ticket1,
                                               first_name='Foo',
                                               last_name='Bar',
                                               email='foo@a.com',
                                               valid=True,
                                               order=cls.old_order)

    def setUp(self):
        response = self.client.post('/reg23/non_free_upgrade/', {
            'id': self.attendee.id,
            'email': 'foo@a.com',
            'ticket': 'T2',
        })
        self.assertEqual(response.status_code, 200)
        self.checkout_fields = extract_payflow_checkout_fields(response)
        self.payflow = self._make_payflow_simulator('/reg23')

    def _assert_unpaid(self):
        self.assertEqual(Order.objects.count(), 1)
        upgrade = Upgrade.objects.get(attendee=self.attendee)
        self.assertFalse(upgrade.valid)
        self.assertIsNone(upgrade.new_order)
        attendee = Attendee.objects.get(id=self.attendee.id)
        self.assertEqual(attendee.badge_type, self.ticket1)
        self.assertEqual(attendee.order, self.old_order)
        self.assertEqual(len(mail.outbox), 0)

    def test_upgrade_declined_without_authcode(self):
        result = self.payflow.submit_payment(self.checkout_fields,
                                             result='114',
                                             respmsg='CSC Mismatch')

        self._assert_declined(result)

    def test_upgrade_result_zero_cscdeclined(self):
        result = self.payflow.submit_payment(self.checkout_fields,
                                             result='0',
                                             respmsg='CSCDECLINED')

        self._assert_declined(result)

    # Defensive check: real Payflow approvals include AUTHCODE.
    def test_upgrade_approved_missing_authcode_fails_validation(self):
        silent_post_data = self.payflow.build_silent_post_data(
            self.checkout_fields)
        del silent_post_data['AUTHCODE']
        result = self.payflow.submit_silent_post(silent_post_data)

        self._assert_validation_failed(result)

    def test_upgrade_valid_approved_completes_upgrade(self):
        result = self.payflow.submit_payment(self.checkout_fields,
                                             result='0',
                                             respmsg='Approved',
                                             authcode='123456')

        self._assert_approved(result, 'Registration Payment Receipt')
        self.assertEqual(Order.objects.count(), 2)
        upgrade = Upgrade.objects.get(attendee=self.attendee)
        self.assertTrue(upgrade.valid)
        self.assertEqual(upgrade.new_order.order_num,
                         self.checkout_fields['USER1'])
        attendee = Attendee.objects.get(id=self.attendee.id)
        self.assertEqual(attendee.badge_type, self.ticket2)
        self.assertEqual(attendee.order, upgrade.new_order)
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, ['foo@a.com'])
