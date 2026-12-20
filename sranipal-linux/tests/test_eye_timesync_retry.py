import unittest
from sranipal_linux.eye_timesync_retry import reference_timesync_retry

class RetryTests(unittest.TestCase):
    def test_success_at_last_reference_attempt_and_ignored_process_failure(self):
        calls=[]
        def process():calls.append('process');return -7
        def update():
            calls.append('update')
            return 0 if len(calls)==1998 else 9
        result=reference_timesync_retry(process,update)
        self.assertEqual((result.status,result.attempts),(0,999))
        self.assertEqual(calls,['process','update']*999)

    def test_exhaustion_does_not_claim_success_or_exceed_budget(self):
        calls=[]
        result=reference_timesync_retry(lambda:None,lambda:calls.append(1) or 5)
        self.assertEqual((result.status,result.attempts),(-1,999))
        self.assertEqual(len(calls),999)
        for limit in (0,1):
            result=reference_timesync_retry(lambda:self.fail(),lambda:self.fail(),limit=limit)
            self.assertEqual((result.status,result.attempts),(-1,0))

    def test_invalid_policy_and_callback_result(self):
        for limit in (-1,True,1001):
            with self.assertRaises(ValueError):reference_timesync_retry(lambda:None,lambda:0,limit=limit)
        with self.assertRaises(ValueError):reference_timesync_retry(lambda:None,lambda:True)
