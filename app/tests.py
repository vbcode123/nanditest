from unittest.mock import patch
from django.test import TestCase, Client
from django.contrib.auth.models import User
from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse

from .models import (
    Reporter,
    Desk,
    SocialMedia,
    News,
    LiveStreamSetting,
    AreaStreamSetting,
    LiveBroadcastSession,
)
from .streaming_relay import relay_manager, generate_broadcast_overlay


class AreaWiseLiveBroadcastTests(TestCase):
    def setUp(self):
        self.admin_user = User.objects.create_superuser('admin_test', 'admin@test.com', 'pass1234')

        self.sm_user = User.objects.create_user('9000000001', password='pass1234')
        self.sm_profile = SocialMedia.objects.create(
            user=self.sm_user, name='SM Operator', phone_number='9000000001'
        )

        self.desk_user = User.objects.create_user('9000000002', password='pass1234')
        self.desk_profile = Desk.objects.create(
            user=self.desk_user, name='Desk Staff', phone_number='9000000002', email='desk@test.com'
        )

        self.bbsr_user = User.objects.create_user('9000000003', password='pass1234')
        self.bbsr_reporter = Reporter.objects.create(
            user=self.bbsr_user,
            name='Ramesh BBSR',
            phone_number='9000000003',
            address='Bhubaneswar',
            district='BBSR',
        )

        self.ctc_user = User.objects.create_user('9000000004', password='pass1234')
        self.ctc_reporter = Reporter.objects.create(
            user=self.ctc_user,
            name='Suresh Cuttack',
            phone_number='9000000004',
            address='Cuttack',
            district='Cuttack',
        )

        self.puri_user = User.objects.create_user('9000000005', password='pass1234')
        self.puri_reporter = Reporter.objects.create(
            user=self.puri_user,
            name='Mahesh Puri',
            phone_number='9000000005',
            address='Puri',
            district='Puri',
        )

        self.default_setting = LiveStreamSetting.objects.create(
            youtube_rtmp_url='rtmp://a.rtmp.youtube.com/live2',
            youtube_stream_key='DEFAULT-MAIN-KEY',
            is_auto_record=True,
            allow_default_fallback=False,
        )

        self.bbsr_area = AreaStreamSetting.objects.create(
            area_name='BBSR',
            channel_name='Nandi Live BBSR',
            youtube_rtmp_url='rtmp://a.rtmp.youtube.com/live2',
            youtube_stream_key='BBSR-YT-KEY-111',
            is_active=True,
        )

        self.ctc_area = AreaStreamSetting.objects.create(
            area_name='Cuttack',
            channel_name='Nandi Live Cuttack',
            youtube_rtmp_url='rtmp://a.rtmp.youtube.com/live2',
            youtube_stream_key='CTC-YT-KEY-222',
            is_active=True,
        )

    def test_stream_keys_strictly_social_media_only(self):
        settings_url = reverse('social_media_live_settings')

        # Admin, Desk, and Reporter cannot access Stream Keys settings
        for u in (self.admin_user, self.desk_user, self.bbsr_user):
            c = Client()
            c.force_login(u)
            resp = c.get(settings_url)
            self.assertEqual(resp.status_code, 302)

        # Social Media staff can access and create a new area channel
        sm_client = Client()
        sm_client.force_login(self.sm_user)
        resp = sm_client.get(settings_url)
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, 'Nandi Live BBSR')

        post_resp = sm_client.post(settings_url, {
            'action': 'save_area',
            'area_name': 'Sambalpur',
            'channel_name': 'Nandi Live Sambalpur',
            'youtube_rtmp_url': 'rtmp://a.rtmp.youtube.com/live2',
            'youtube_stream_key': 'SBP-KEY-333',
            'is_active': 'on',
        })
        self.assertEqual(post_resp.status_code, 302)
        sbp = AreaStreamSetting.find_for_area('sambalpur')
        self.assertIsNotNone(sbp)
        self.assertEqual(sbp.youtube_stream_key, 'SBP-KEY-333')

    def test_reporter_area_dropdown_excludes_configured_areas(self):
        settings_url = reverse('social_media_live_settings')
        sm_client = Client()
        sm_client.force_login(self.sm_user)

        # BBSR and Cuttack are already configured; Puri reporter is NOT configured yet
        resp = sm_client.get(settings_url)
        self.assertEqual(resp.status_code, 200)
        available = resp.context['available_reporter_areas']
        self.assertEqual(available, ['Puri'])

        # Save Puri via dropdown
        sm_client.post(settings_url, {
            'action': 'save_area',
            'area_name': 'Puri',
            'channel_name': 'Nandi Live Puri',
            'youtube_rtmp_url': 'rtmp://a.rtmp.youtube.com/live2',
            'youtube_stream_key': 'PURI-KEY-444',
            'is_active': 'on',
        })
        resp_after = sm_client.get(settings_url)
        self.assertEqual(resp_after.context['available_reporter_areas'], [])

        # Delete Puri -> it reappears in dropdown
        puri_obj = AreaStreamSetting.find_for_area('Puri')
        sm_client.post(settings_url, {
            'action': 'delete_area',
            'area_id': puri_obj.pk,
        })
        resp_reappear = sm_client.get(settings_url)
        self.assertEqual(resp_reappear.context['available_reporter_areas'], ['Puri'])

        # Custom area creation works via __custom__
        sm_client.post(settings_url, {
            'action': 'save_area',
            'area_name': '__custom__',
            'custom_area_name': 'Balasore',
            'channel_name': 'Nandi Live Balasore',
            'youtube_rtmp_url': 'rtmp://a.rtmp.youtube.com/live2',
            'youtube_stream_key': 'BLS-KEY-555',
            'is_active': 'on',
        })
        self.assertIsNotNone(AreaStreamSetting.find_for_area('Balasore'))

    def test_area_routing_strict_isolation_and_fallback(self):
        # BBSR resolves strictly to BBSR key (case-insensitive)
        urls, ch_name, err = relay_manager._resolve_target_urls('youtube', district=' bbsr ')
        self.assertIsNone(err)
        self.assertEqual(ch_name, 'Nandi Live BBSR')
        self.assertEqual(urls, ['rtmp://a.rtmp.youtube.com/live2/BBSR-YT-KEY-111'])

        # Unconfigured area Puri is blocked when allow_default_fallback=False
        urls, _ch, err = relay_manager._resolve_target_urls('youtube', district='Puri')
        self.assertEqual(urls, [])
        self.assertIn('Puri', err)

        # If allow_default_fallback=True, Puri falls back to Default channel
        self.default_setting.allow_default_fallback = True
        self.default_setting.save()
        urls, ch_name, err = relay_manager._resolve_target_urls('youtube', district='Puri')
        self.assertIsNone(err)
        self.assertEqual(urls, ['rtmp://a.rtmp.youtube.com/live2/DEFAULT-MAIN-KEY'])

        # Paused area is always blocked
        self.ctc_area.is_active = False
        self.ctc_area.save()
        urls, _ch, err = relay_manager._resolve_target_urls('youtube', district='Cuttack')
        self.assertEqual(urls, [])
        self.assertIn('disabled', err)

    @patch('app.streaming_relay.StreamingRelayManager.start_session', return_value=(True, 'Relay started'))
    def test_one_at_a_time_live_and_reporter_stop_flow(self, mock_start):
        bbsr_client = Client()
        bbsr_client.force_login(self.bbsr_user)
        ctc_client = Client()
        ctc_client.force_login(self.ctc_user)
        sm_client = Client()
        sm_client.force_login(self.sm_user)

        # 1. Unconfigured Puri reporter is blocked on request
        puri_client = Client()
        puri_client.force_login(self.puri_user)
        puri_req = puri_client.post(reverse('api_reporter_request_live'), {
            'headline': 'Puri Update',
            'broadcast_type': 'camera',
        })
        self.assertEqual(puri_req.status_code, 400)

        # 2. BBSR reporter requests live -> bound to Nandi Live BBSR
        req1 = bbsr_client.post(reverse('api_reporter_request_live'), {
            'headline': 'BBSR Breaking News',
            'district': 'Cuttack',  # Attempted spoof should still bind to reporter.district ('BBSR')
            'broadcast_type': 'camera',
        })
        self.assertEqual(req1.status_code, 200)
        d1 = req1.json()
        self.assertTrue(d1['success'])
        self.assertEqual(d1['district'], 'BBSR')
        self.assertEqual(d1['target_channel_name'], 'Nandi Live BBSR')
        s1_id = d1['session_id']

        # 3. Cuttack reporter also requests live (queued in pending)
        req2 = ctc_client.post(reverse('api_reporter_request_live'), {
            'headline': 'Cuttack Live',
            'broadcast_type': 'camera',
        })
        self.assertEqual(req2.status_code, 200)
        s2_id = req2.json()['session_id']

        # 4. Social Media approves BBSR -> goes LIVE on BBSR area channel
        app1 = sm_client.post(reverse('api_social_approve_live'), {
            'session_id': s1_id,
            'destination': 'youtube',
        })
        self.assertEqual(app1.status_code, 200)
        self.assertTrue(app1.json()['success'])
        mock_start.assert_called_once()
        _, kwargs = mock_start.call_args
        self.assertEqual(kwargs['district'], 'BBSR')
        self.assertEqual(kwargs['area_channel'], self.bbsr_area)

        # 5. Trying to approve Cuttack while BBSR is LIVE is blocked (1-at-a-time rule)
        app2_blocked = sm_client.post(reverse('api_social_approve_live'), {
            'session_id': s2_id,
            'destination': 'youtube',
        })
        self.assertEqual(app2_blocked.status_code, 400)
        self.assertIn('already LIVE', app2_blocked.json()['error'])

        # 6. BBSR Reporter stops their own broadcast
        stop1 = bbsr_client.post(reverse('api_social_stop_live'), {
            'session_id': s1_id,
            'reason': 'Reporter ended session',
        })
        self.assertEqual(stop1.status_code, 200)
        self.assertEqual(LiveBroadcastSession.objects.get(pk=s1_id).status, 'ended')

        # 7. Now Cuttack can be approved and go live
        app2_ok = sm_client.post(reverse('api_social_approve_live'), {
            'session_id': s2_id,
            'destination': 'youtube',
        })
        self.assertEqual(app2_ok.status_code, 200)
        self.assertEqual(app2_ok.json()['target_channel_name'], 'Nandi Live Cuttack')

    def test_missing_photo_returns_404_and_save_recording_archives_news(self):
        bbsr_client = Client()
        bbsr_client.force_login(self.bbsr_user)

        # Missing reporter photo returns 404 (not NameError)
        photo_resp = bbsr_client.get(reverse('reporter_live_photo'))
        self.assertEqual(photo_resp.status_code, 404)

        # Save recording auto-archives a valid News entry with author & returns news_id
        sess = LiveBroadcastSession.objects.create(
            reporter=self.bbsr_reporter,
            headline='Archive Test Story',
            district='BBSR',
            area_channel=self.bbsr_area,
            target_channel_name='Nandi Live BBSR',
            status='ended',
        )
        dummy_video = SimpleUploadedFile('test_rec.webm', b'webm-bytes', content_type='video/webm')
        save_resp = bbsr_client.post(reverse('api_live_save_recording'), {
            'session_id': sess.pk,
            'video_file': dummy_video,
        })
        self.assertEqual(save_resp.status_code, 200)
        payload = save_resp.json()
        self.assertTrue(payload['success'])
        self.assertIsNotNone(payload['news_id'])
        archived = News.objects.get(pk=payload['news_id'])
        self.assertEqual(archived.author, self.bbsr_user)
        self.assertEqual(archived.district, 'BBSR')

    def test_overlay_generator_no_unbound_local_error(self):
        import tempfile, os
        out_path = os.path.join(tempfile.gettempdir(), 'test_overlay_nandi.png')
        ok, res = generate_broadcast_overlay(out_path, headline='BBSR Live', district='BBSR', reporter_name='Ramesh')
        self.assertTrue(ok, res)
        if os.path.exists(out_path):
            os.remove(out_path)
