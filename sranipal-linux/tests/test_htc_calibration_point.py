import math
import struct
import unittest
from unittest.mock import Mock
from sranipal_linux.tobii_commands import calibration_point_from_htc
from sranipal_linux.calibration_workflow import CalibrationWorkflow, WorkflowState
from sranipal_linux.tobii_commands import calibration_point

class HtcCalibrationPointTests(unittest.TestCase):
    def test_axes_scale_and_signed_zero(self):
        point=calibration_point_from_htc((0.,-0.,1.5))
        self.assertEqual(struct.pack('<3f',*point),struct.pack('<3f',-0.,-0.,1500.))
        self.assertEqual(calibration_point_from_htc((1.,-2.,3.)),(-1000.,-2000.,3000.))

    def test_rejects_invalid_input(self):
        for point in ((1,2),(1,2,3,4),(True,1,2),(math.nan,0,0),(math.inf,0,0),(1e40,0,0),(1e38,0,0),None):
            with self.subTest(point=point),self.assertRaises(ValueError):
                calibration_point_from_htc(point)

    def test_workflow_passes_converted_coordinates_to_device_session(self):
        session=Mock()
        session.calibrate.return_value=calibration_point(7,(-100.,200.,300.),eyes=3)
        workflow=CalibrationWorkflow(session)
        workflow.state=WorkflowState.COLLECTING
        workflow.collect_htc((.1,.2,.3))
        expected=calibration_point_from_htc((.1,.2,.3))
        session.calibrate.assert_called_once_with('collect',expected,eyes=3,per_eye_results=False)
        self.assertEqual(workflow.state,WorkflowState.WAITING_POINT)
