import smtplib
import ssl
import pytest
from email_system.mail_problems import temporary_delivery_failure
from email_system.mailer import DeliveryUncertain,PermanentDeliveryError


@pytest.mark.parametrize('error,expected',[
    (TimeoutError('timeout'),True),(ConnectionRefusedError('offline'),True),
    (smtplib.SMTPDataError(451,b'busy'),True),(smtplib.SMTPDataError(550,b'no'),False),
    (smtplib.SMTPAuthenticationError(535,b'bad password'),False),
    (ssl.SSLCertVerificationError('certificate invalid'),False),
    (DeliveryUncertain('submitted'),False),(PermanentDeliveryError('permanent'),False),
    (ValueError('invalid data'),False),(RuntimeError('unknown'),False),
    (FileNotFoundError('file absent'),False),
    (smtplib.SMTPRecipientsRefused({'a@example.test':(450,b'busy')}),True),
    (smtplib.SMTPRecipientsRefused({'a@example.test':(450,b'busy'),'b@example.test':(550,b'no')}),False),
])
def test_only_identified_temporary_delivery_errors_enter_slow_queue(error,expected):
    assert temporary_delivery_failure(error) is expected
