import unittest
import monitor
from unittest.mock import Mock, patch

NAMES = ("youtube", "twitch", "kick", "moblin")
OFF = dict.fromkeys(NAMES, False)

class LifecycleTests(unittest.TestCase):
    def test_direct_and_local_one_message(self):
        states = dict(OFF, twitch=True)
        action, history = monitor.decide(states, None, {}, 1)
        self.assertEqual(action, "start")
        for active in (dict(states, youtube=True), dict(states, moblin=True), dict(OFF, kick=True)):
            action, history = monitor.decide(active, "123", history, 61)
            self.assertEqual(action, "hold")
    def test_global_offline_grace(self):
        history = {}
        for timestamp, expected in [(100, "hold"), (160, "hold"), (220, "hold"), (280, "end")]:
            action,history = monitor.decide(OFF, "123", history, timestamp)
            self.assertEqual(action, expected)
    def test_reconnect_resets_grace(self):
        action, history = monitor.decide(OFF, "123", {}, 100)
        action, history = monitor.decide(OFF, "123", history, 160)
        action, history = monitor.decide(dict(OFF, kick=True), "123", history, 220)
        self.assertEqual(action, "hold")
        self.assertIsNone(history["offline_since"])
        action, history = monitor.decide(OFF, "123", history, 280)
        self.assertEqual(action, "hold")
    def test_api_failure_never_deletes(self):
        _, history = monitor.decide(OFF, "123", {}, 100)
        for t in range(160, 500, 60):
            action, history = monitor.decide(dict(OFF, youtube=None), "123", history, t)
            self.assertEqual(action, "hold")
            self.assertIsNone(history["offline_since"])
    def test_known_live_other_unknown_still_start(self):
        self.assertEqual(monitor.decide(dict(OFF, twitch=True, kick=None), None, {}, 0)[0], "start")
    def test_restart_or_clock_jump_resets_grace(self):
        _, history = monitor.decide(OFF, "123", {}, 100)
        action, history = monitor.decide(OFF, "123", history, 999)
        self.assertEqual(action, "hold")
        self.assertEqual(history["offline_since"],999)
    def test_new_id_resets_grace(self):
        _, history = monitor.decide(OFF, "123", {}, 100)
        action, history = monitor.decide(OFF, "124", history, 160)
        self.assertEqual(history["offline_since"],160)
    def test_no_tracked_id_no_delete(self):
        self.assertEqual(monitor.decide(OFF, None, {}, 999)[0], "hold")

class PlatformTests(unittest.TestCase):
    def test_twitch_live_and_offline(self):
        api = Mock()
        api.client_id = "fake"
        api.channel_id = None
        api.get.side_effect = [{"data":[{"login":"streamer","id":"42"}]},
                               {"data":[{"user_id":"42","type":"live"}]},
                               {"data":[]}]
        self.assertTrue(monitor.twitch_status(api, "streamer"))
        self.assertFalse(monitor.twitch_status(api, "streamer"))
    def test_twitch_wrong_channel_unknown(self):
        api = Mock(channel_id=None)
        api.get.return_value = {"data":[]}
        with self.assertRaises(ValueError):
            monitor.twitch_status(api, "invalid")
    def test_kick_live_and_offline(self):
        api=Mock()
        api.get.side_effect=[{"data":[{"slug":"streamer","stream":{"is_live":True}}]},
                             {"data":[{"slug":"streamer","stream":{"is_live":False}}]}]
        self.assertTrue(monitor.kick_status(api,"streamer"))
        self.assertFalse(monitor.kick_status(api,"streamer"))
    def test_kick_missing_status_unknown(self):
        api=Mock()
        api.get.return_value={"data":[{"slug":"streamer","stream":{}}]}
        with self.assertRaises(ValueError):
            monitor.kick_status(api,"streamer")
    def youtube(self, statuses):
        yt = monitor.YouTube("@streamer", "/nonexistent")
        yt.connect=Mock()
        yt.connect.return_value.channels.return_value.list.return_value.execute.return_value = {
            "items":[{"id":"UC123","snippet":{"customUrl":"@streamer"}}]}
        yt.connect.return_value.liveBroadcasts.return_value.list.return_value.execute.return_value = {
            "items":[{"snippet":{"channelId":"UC123"},"status":{"lifeCycleStatus":l,"privacyStatus":p}}
                     for l,p in statuses]}
        return yt
    def test_youtube_only_never_queries_other_platforms(self):
        sources=monitor.Sources({"platforms":["youtube"],"youtube_handle":"@streamer"})
        sources.youtube.live=Mock(return_value=False)
        self.assertEqual(sources.statuses(),{"youtube":False})
        history={}
        for t in (0,60,120,180):
            action,history=monitor.decide({"youtube":False,"moblin":False},"123",history,t)
        self.assertEqual(action,"end")
    def test_youtube_public_only(self):
        self.assertTrue(self.youtube([("live","public")]).live())
        self.assertFalse(self.youtube([("live","unlisted"),("testing","public")]).live())
        self.assertFalse(self.youtube([]).live())
    def test_wrong_youtube_account_unknown(self):
        yt = self.youtube([])
        yt.handle = "wrong"
        with self.assertRaises(RuntimeError):
            yt.live()

if __name__ == "__main__":
    unittest.main()
