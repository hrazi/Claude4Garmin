import unittest
from coach.garmin_timeseries import heart_rate_day, activity_day


class TimeseriesTests(unittest.TestCase):
    def test_hr_filters_missing_values_and_deduplicates_timestamps(self):
        d=heart_rate_day("2026-12-26",{"heartRateValues":[
            [1798272000000,60],[1798272000000,60],[1798272120000,None],
            [1798272240000,-1],[1798272360000,0],[1798272480000,72],
        ]})
        self.assertEqual(d["samples"],[(1798272000,60),(1798272480,72)])

    def test_steps_preserve_recorded_zero_and_parse_gmt_not_local(self):
        d=activity_day("2026-12-26",[
            {"startGMT":"2026-12-26T08:00:00","endGMT":"2026-12-26T08:15:00","steps":0},
            {"startGMT":"2026-12-26T08:15:00Z","endGMT":"2026-12-26T08:30:00Z","steps":50},
            {"startGMT":"bad","endGMT":"bad","steps":100},
        ])
        self.assertEqual(len(d["intervals"]),2)
        self.assertEqual(d["intervals"][0][2],0)
        self.assertEqual(d["intervals"][1][0]-d["intervals"][0][0],900)

if __name__=="__main__": unittest.main()
