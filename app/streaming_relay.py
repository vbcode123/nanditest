"""
Real-time RTMP Streaming Relay Engine for Nandi Live Newsroom.
Receives incoming live video chunks from Reporter's mobile browser (WebM / MediaRecorder)
and transcodes / relays them via FFmpeg to YouTube Live & Facebook Live RTMP endpoints.
"""

import os
import sys
import shutil
import logging
import subprocess
import threading
import time
from pathlib import Path

logger = logging.getLogger(__name__)

class RelaySession:
    def __init__(self, session_id, target_urls):
        self.session_id = session_id
        self.target_urls = target_urls # list of RTMP URLs
        self.process = None
        self.lock = threading.RLock()
        self.is_active = False
        self.chunks_received = 0
        self.bytes_relayed = 0
        self.started_at = None
        self.error_message = None
        self.latest_preview_frame = None
        self.latest_preview_time = 0
        self.log_file = None
        self.last_chunk_index = -1
        self.ffmpeg_path = shutil.which('ffmpeg') or 'ffmpeg'

    def start(self):
        with self.lock:
            if self.is_active and self.process and self.process.poll() is None:
                return True

            if not shutil.which('ffmpeg'):
                self.error_message = "FFmpeg is not installed on this server. Install via 'sudo apt install -y ffmpeg'."
                logger.error(f"[Relay {self.session_id}] {self.error_message}")
                return False

            if not self.target_urls:
                self.error_message = "No valid RTMP destination URL or stream key configured."
                logger.error(f"[Relay {self.session_id}] {self.error_message}")
                return False

            try:
                # Build FFmpeg command for low-latency live broadcast
                # Primary RTMP target (YouTube / Facebook)
                primary_url = self.target_urls[0]

                cmd = [
                    self.ffmpeg_path,
                    '-y',
                    '-loglevel', 'warning',
                    '-fflags', '+genpts+discardcorrupt',
                    '-err_detect', 'ignore_err',
                    '-avoid_negative_ts', 'make_zero',
                    '-analyzeduration', '2000000',
                    '-probesize', '2000000',
                    '-thread_queue_size', '512',
                    '-f', 'matroska',               # Accepts WebM (VP8/VP9/H264) & Matroska streams cleanly
                    '-i', 'pipe:0',                 # Read chunks from stdin
                    '-vf', 'fps=30,scale=1280:720:force_original_aspect_ratio=decrease,pad=1280:720:(ow-iw)/2:(oh-ih)/2',
                    '-c:v', 'libx264',              # H.264 video codec required by YouTube/FB
                    '-preset', 'veryfast',          # Fast encoding for real-time
                    '-tune', 'zerolatency',         # Low latency tuning
                    '-g', '60',                     # Keyframe every 2 seconds (mandatory for YouTube)
                    '-keyint_min', '30',
                    '-b:v', '2500k',                # 2.5 Mbps 720p broadcast bitrate
                    '-maxrate', '2800k',
                    '-bufsize', '5000k',
                    '-pix_fmt', 'yuv420p',
                    '-c:a', 'aac',                  # AAC audio
                    '-b:a', '128k',
                    '-ar', '44100',
                    '-ac', '2',
                    '-af', 'aresample=async=1',
                    '-max_muxing_queue_size', '1024',
                    '-flvflags', 'no_duration_filesize',
                ]

                if len(self.target_urls) > 1:
                    # Multi-destination broadcast (YouTube + Facebook) via tee muxer
                    tee_targets = "|".join([f"[f=flv:onfail=ignore]{url}" for url in self.target_urls])
                    cmd.extend(['-f', 'tee', '-map', '0:v', '-map', '0:a', tee_targets])
                else:
                    cmd.extend(['-f', 'flv', primary_url])

                # Pipe stderr to log file to avoid OS buffer deadlocks (prevent pipe freezing)
                import tempfile
                log_path = Path(tempfile.gettempdir()) / f"ffmpeg_camera_{self.session_id}.log"
                self.log_file = open(log_path, 'wb')

                # Launch FFmpeg process with piped stdin and file-backed stderr
                self.process = subprocess.Popen(
                    cmd,
                    stdin=subprocess.PIPE,
                    stdout=subprocess.DEVNULL,
                    stderr=self.log_file
                )

                self.is_active = True
                self.started_at = time.time()
                self.chunks_received = 0
                self.bytes_relayed = 0
                self.error_message = None

                logger.info(f"[Relay {self.session_id}] FFmpeg relay launched successfully to {primary_url.split('/')[:3]}")
                return True

            except FileNotFoundError:
                self.error_message = "FFmpeg executable not found in system PATH."
                logger.error(f"[Relay {self.session_id}] {self.error_message}")
                self.is_active = False
                return False
            except Exception as e:
                self.error_message = str(e)
                logger.error(f"[Relay {self.session_id}] Failed to start FFmpeg relay: {e}", exc_info=True)
                self.is_active = False
                return False

    def write_chunk(self, chunk_bytes, chunk_index=None):
        with self.lock:
            if chunk_index is not None:
                if chunk_index <= self.last_chunk_index:
                    logger.debug(f"[Relay {self.session_id}] Skipping duplicate/stale chunk {chunk_index} (last={self.last_chunk_index})")
                    return True, "Duplicate chunk skipped"
                if self.last_chunk_index >= 0 and chunk_index > self.last_chunk_index + 1:
                    logger.warning(f"[Relay {self.session_id}] Chunk gap detected: expected {self.last_chunk_index + 1}, got {chunk_index}")

            if not self.is_active or not self.process:
                # Only initialize a fresh FFmpeg process from chunk 0 (which contains WebM/MKV header)
                if chunk_index is not None and chunk_index > 0 and self.last_chunk_index >= 0:
                    return False, self.error_message or "Relay stopped mid-stream"
                started = self.start()
                if not started:
                    return False, self.error_message or "Failed to initialize relay"

            # Check if FFmpeg has crashed or exited
            poll_code = self.process.poll()
            if poll_code is not None:
                err_str = f"Process exited with code {poll_code}"
                try:
                    if hasattr(self, 'log_file') and self.log_file:
                        self.log_file.flush()
                        with open(self.log_file.name, 'r', errors='ignore') as lf:
                            err_str = lf.read()[-300:] or err_str
                except Exception:
                    pass
                self.is_active = False
                self.error_message = f"FFmpeg relay exited: {err_str}"
                logger.warning(f"[Relay {self.session_id}] {self.error_message}")
                return False, self.error_message

            try:
                self.process.stdin.write(chunk_bytes)
                self.process.stdin.flush()
                self.chunks_received += 1
                self.bytes_relayed += len(chunk_bytes)
                if chunk_index is not None:
                    self.last_chunk_index = chunk_index
                return True, "Chunk relayed"
            except (BrokenPipeError, OSError) as e:
                self.is_active = False
                self.error_message = f"Relay broken pipe (stream disconnected): {e}"
                logger.error(f"[Relay {self.session_id}] {self.error_message}")
                return False, self.error_message

    def stop(self):
        with self.lock:
            self.is_active = False
            if self.process:
                try:
                    if self.process.stdin:
                        self.process.stdin.close()
                    self.process.wait(timeout=2)
                except Exception:
                    try:
                        self.process.terminate()
                        self.process.wait(timeout=1)
                    except Exception:
                        self.process.kill()
                finally:
                    self.process = None

            if hasattr(self, 'log_file') and self.log_file and not self.log_file.closed:
                try:
                    self.log_file.close()
                except Exception:
                    pass

            logger.info(f"[Relay {self.session_id}] FFmpeg relay stopped. Total chunks: {self.chunks_received}, bytes: {self.bytes_relayed}")


def generate_broadcast_overlay(output_path, headline="Live Coverage", district="", reporter_name="", logo_path=None, reporter_photo_path=None):
    """
    Generates a 1280x720 transparent RGBA broadcast plate containing:
      - Top-right: Nandi Live logo (scaled, crisp)
      - Top-left: Crimson red LIVE pill badge
      - Bottom-left: Reporter circular avatar photo + Name & District identification chip
      - Bottom: Sleek dark lower-third strap with red BREAKING tag & headline text.
    """
    try:
        from PIL import Image, ImageDraw, ImageFont
        
        overlay = Image.new('RGBA', (1280, 720), (0, 0, 0, 0))
        draw = ImageDraw.Draw(overlay)

        # Font loaders with full Odia Unicode Script Support (load early for fallbacks)
        font_bold = None
        for p in [
            'C:/Windows/Fonts/Nirmala.ttc',
            '/usr/share/fonts/truetype/noto/NotoSansOriya-Bold.ttf',
            '/usr/share/fonts/opentype/noto/NotoSansOriya-Bold.otf',
            'C:/Windows/Fonts/arialbd.ttf',
            '/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf',
            '/usr/share/fonts/truetype/freefont/FreeSansBold.ttf'
        ]:
            if os.path.exists(p):
                try:
                    font_bold = ImageFont.truetype(p, 20)
                    break
                except Exception:
                    pass
        if not font_bold:
            font_bold = ImageFont.load_default()

        # 0. Subtle Center-Left Broadcast Watermark ("NANDI LIVE")
        watermark_font = None
        for p in [
            'C:/Windows/Fonts/arialbd.ttf',
            '/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf',
            '/usr/share/fonts/truetype/freefont/FreeSansBold.ttf',
            'C:/Windows/Fonts/Nirmala.ttc',
        ]:
            if os.path.exists(p):
                try:
                    watermark_font = ImageFont.truetype(p, 34)
                    break
                except Exception:
                    pass
        if not watermark_font:
            watermark_font = font_bold

        wm_text = "NANDI LIVE"
        try:
            bbox = draw.textbbox((0, 0), wm_text, font=watermark_font)
            wm_w = bbox[2] - bbox[0]
            wm_h = bbox[3] - bbox[1]
        except Exception:
            wm_w, wm_h = len(wm_text) * 18, 34
        wm_x = 320 - (wm_w // 2)
        wm_y = 330 - (wm_h // 2)
        draw.text((wm_x + 1, wm_y + 1), wm_text, fill=(15, 23, 42, 75), font=watermark_font)
        draw.text((wm_x, wm_y), wm_text, fill=(226, 232, 240, 96), font=watermark_font)

        # 1. Top-Right: Logo
        if not logo_path or not os.path.exists(logo_path):
            base_dir = Path(__file__).resolve().parent
            logo_path = os.path.join(base_dir, 'static', 'images', 'nandi.png')

        if os.path.exists(logo_path):
            try:
                logo = Image.open(logo_path).convert('RGBA')
                logo.thumbnail((160, 75), Image.Resampling.LANCZOS)
                lx = 1280 - logo.width - 35
                ly = 25

                # Rounded corner mask for clean TV badge look
                mask = Image.new('L', logo.size, 0)
                mask_draw = ImageDraw.Draw(mask)
                mask_draw.rounded_rectangle([0, 0, logo.width - 1, logo.height - 1], radius=8, fill=255)

                draw.rounded_rectangle([lx - 6, ly - 4, lx + logo.width + 6, ly + logo.height + 4], radius=10, fill=(11, 15, 25, 235), outline=(220, 38, 38, 240), width=2)
                overlay.paste(logo, (lx, ly), mask=mask)
            except Exception as e:
                logger.warning(f"Failed to paste logo on overlay: {e}")

        # 2. Top-Left: LIVE Badge
        draw.rounded_rectangle([35, 25, 155, 68], radius=8, fill=(220, 38, 38, 240))
        draw.ellipse([48, 38, 62, 52], fill=(255, 255, 255, 255))
        draw.text((70, 35), 'LIVE', fill=(255, 255, 255, 255), font=font_bold)

        # Text Font with Odia / English support
        text_font = None
        for p in [
            'C:/Windows/Fonts/Nirmala.ttc',
            '/usr/share/fonts/truetype/noto/NotoSansOriya-Bold.ttf',
            '/usr/share/fonts/truetype/noto/NotoSansOriya-Regular.ttf',
            '/usr/share/fonts/opentype/noto/NotoSansOriya-Regular.otf',
            'C:/Windows/Fonts/arial.ttf',
            '/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf',
            '/usr/share/fonts/truetype/freefont/FreeSans.ttf'
        ]:
            if os.path.exists(p):
                try:
                    text_font = ImageFont.truetype(p, 20)
                    break
                except Exception:
                    pass
        if not text_font:
            text_font = ImageFont.load_default()

        # 3. Reporter Square Photo Box & Adjacent Name/District Badge (above strap)
        if reporter_name:
            rep_text = f"{reporter_name}" + (f"  |  {district.upper()}" if district else "")
            text_w = int(draw.textlength(rep_text, font=text_font)) if hasattr(draw, 'textlength') else len(rep_text) * 11

            photo_size = 78
            photo_x = 40
            photo_y = 554

            # A. Draw Square Photo Box (Before Name)
            photo_drawn = False
            if reporter_photo_path and os.path.exists(reporter_photo_path):
                try:
                    rep_img = Image.open(reporter_photo_path).convert('RGBA')
                    min_dim = min(rep_img.size)
                    crop_x = (rep_img.width - min_dim) // 2
                    crop_y = (rep_img.height - min_dim) // 2
                    rep_img = rep_img.crop((crop_x, crop_y, crop_x + min_dim, crop_y + min_dim))
                    rep_img = rep_img.resize((photo_size, photo_size), Image.Resampling.LANCZOS)

                    mask = Image.new('L', (photo_size, photo_size), 0)
                    mask_draw = ImageDraw.Draw(mask)
                    mask_draw.rounded_rectangle([0, 0, photo_size - 1, photo_size - 1], radius=8, fill=255)

                    overlay.paste(rep_img, (photo_x, photo_y), mask=mask)
                    # Amber border around square photo
                    draw.rounded_rectangle([photo_x, photo_y, photo_x + photo_size, photo_y + photo_size], radius=8, outline=(245, 158, 11, 255), width=3)
                    photo_drawn = True
                except Exception as e:
                    logger.warning(f"Failed to paste reporter photo on overlay: {e}")

            if not photo_drawn:
                # Fallback square avatar with initials badge
                draw.rounded_rectangle([photo_x, photo_y, photo_x + photo_size, photo_y + photo_size], radius=8, fill=(15, 23, 42, 245), outline=(245, 158, 11, 255), width=3)
                initials = "".join([w[0] for w in reporter_name.split() if w])[:2].upper() or "🎤"
                try:
                    draw.text((photo_x + 22, photo_y + 24), initials, fill=(245, 158, 11, 255), font=text_font)
                except Exception:
                    pass

            # B. Draw Reporter Name & District Badge (Right next to square photo)
            badge_x = photo_x + photo_size + 12
            badge_h = 46
            badge_y = photo_y + (photo_size - badge_h) // 2
            badge_w = min(560, max(180, text_w + 36))

            draw.rounded_rectangle([badge_x, badge_y, badge_x + badge_w, badge_y + badge_h], radius=6, fill=(15, 23, 42, 235))
            draw.rectangle([badge_x, badge_y, badge_x + 5, badge_y + badge_h], fill=(245, 158, 11, 255))
            draw.text((badge_x + 16, badge_y + 13), rep_text, fill=(248, 250, 252, 255), font=text_font)

        # 4. Bottom Strap
        draw.rectangle([0, 645, 1280, 705], fill=(15, 23, 42, 235))
        draw.rectangle([0, 642, 1280, 645], fill=(245, 158, 11, 255))
        draw.rectangle([0, 645, 175, 705], fill=(220, 38, 38, 255))
        draw.text((25, 662), 'BREAKING', fill=(255, 255, 255, 255), font=font_bold)

        disp_text = f"{district.upper()} | {headline}" if (district and not reporter_name) else headline
        if len(disp_text) > 85:
            disp_text = disp_text[:82] + "..."

        draw.text((195, 662), disp_text, fill=(255, 255, 255, 255), font=text_font)

        os.makedirs(os.path.dirname(os.path.abspath(output_path)), exist_ok=True)
        overlay.save(output_path, format='PNG')
        return True, output_path
    except Exception as e:
        logger.error(f"Error generating broadcast overlay: {e}", exc_info=True)
        return False, str(e)


class RecordedRelaySession:
    """
    Broadcasts a pre-recorded video file (MP4/WebM) to RTMP live destinations (YouTube/Facebook)
    in real time (-re), with optional TV news overlay (Nandi Live logo, LIVE badge, Breaking strap, reporter photo).
    """
    def __init__(self, session_id, video_path, target_urls, overlay_graphics=True, headline='', district='', reporter_name='', reporter_photo_path=None):
        self.session_id = str(session_id)
        self.video_path = str(video_path)
        self.target_urls = target_urls
        self.overlay_graphics = overlay_graphics
        self.headline = headline or "Live Broadcast"
        self.district = district or ""
        self.reporter_name = reporter_name or ""
        self.reporter_photo_path = reporter_photo_path
        self.process = None
        self.lock = threading.RLock()
        self.is_active = False
        self.started_at = None
        self.error_message = None
        self.latest_preview_frame = None
        self.latest_preview_time = 0
        self.ffmpeg_path = shutil.which('ffmpeg') or 'ffmpeg'
        self.overlay_path = None
        self.monitor_thread = None
        self.log_file = None
        self.is_recorded = True

    def start(self):
        with self.lock:
            if self.is_active and self.process and self.process.poll() is None:
                return True

            if not shutil.which('ffmpeg'):
                self.error_message = "FFmpeg is not installed on this server. Install via 'sudo apt install -y ffmpeg'."
                logger.error(f"[RecordedRelay {self.session_id}] {self.error_message}")
                return False

            if not os.path.exists(self.video_path):
                self.error_message = f"Source video file not found at {self.video_path}"
                logger.error(f"[RecordedRelay {self.session_id}] {self.error_message}")
                return False

            if not self.target_urls:
                self.error_message = "No valid RTMP destination URL or stream key configured."
                logger.error(f"[RecordedRelay {self.session_id}] {self.error_message}")
                return False

            primary_url = self.target_urls[0]

            # Generate overlay if requested
            self.overlay_path = None
            if self.overlay_graphics:
                import tempfile
                ov_path = os.path.join(tempfile.gettempdir(), f"overlay_{self.session_id}.png")
                ok, res = generate_broadcast_overlay(
                    ov_path,
                    headline=self.headline,
                    district=self.district,
                    reporter_name=self.reporter_name,
                    reporter_photo_path=self.reporter_photo_path
                )
                if ok:
                    self.overlay_path = ov_path
                    try:
                        import base64
                        with open(ov_path, 'rb') as f:
                            self.latest_preview_frame = 'data:image/png;base64,' + base64.b64encode(f.read()).decode('utf-8')
                            self.latest_preview_time = time.time()
                    except Exception:
                        pass

            # Probe audio to see if the video has an audio track
            has_audio = True
            try:
                probe_bin = shutil.which('ffprobe') or 'ffprobe'
                probe_res = subprocess.run(
                    [probe_bin, '-v', 'error', '-select_streams', 'a', '-show_entries', 'stream=index', '-of', 'csv=p=0', self.video_path],
                    capture_output=True, text=True, timeout=5
                )
                if not probe_res.stdout.strip():
                    has_audio = False
            except Exception:
                has_audio = True

            cmd = [
                self.ffmpeg_path,
                '-y',
                '-loglevel', 'warning',
                '-fflags', '+genpts+discardcorrupt',
                '-avoid_negative_ts', 'make_zero',
                '-re',                          # Ingest at native real-time speed
                '-i', self.video_path,
            ]

            input_count = 1
            if self.overlay_path and os.path.exists(self.overlay_path):
                cmd.extend(['-loop', '1', '-i', self.overlay_path])
                overlay_input_idx = input_count
                input_count += 1
                filter_str = (
                    f'[0:v]scale=1280:720:force_original_aspect_ratio=decrease,pad=1280:720:(ow-iw)/2:(oh-ih)/2[scaled]; '
                    f'[scaled][{overlay_input_idx}:v]overlay=0:0:shortest=1[outv]'
                )
            else:
                filter_str = '[0:v]scale=1280:720:force_original_aspect_ratio=decrease,pad=1280:720:(ow-iw)/2:(oh-ih)/2[outv]'

            if not has_audio:
                # Add silent stereo audio fallback to keep YouTube Live RTMP connection alive
                cmd.extend(['-f', 'lavfi', '-i', 'anullsrc=channel_layout=stereo:sample_rate=44100'])
                audio_input_idx = input_count
                input_count += 1
                audio_map = f'{audio_input_idx}:a'
            else:
                audio_map = '0:a:0?'

            cmd.extend([
                '-filter_complex', filter_str,
                '-map', '[outv]',
                '-map', audio_map,
                '-c:v', 'libx264',
                '-preset', 'veryfast',
                '-tune', 'zerolatency',
                '-r', '30',
                '-g', '60',
                '-keyint_min', '30',
                '-b:v', '2500k',
                '-maxrate', '2800k',
                '-bufsize', '5000k',
                '-pix_fmt', 'yuv420p',
                '-c:a', 'aac',
                '-b:a', '128k',
                '-ar', '44100',
                '-ac', '2',
                '-af', 'aresample=async=1',
                '-max_muxing_queue_size', '1024',
                '-flvflags', 'no_duration_filesize',
                '-shortest',
            ])

            if len(self.target_urls) > 1:
                tee_targets = "|".join([f"[f=flv:onfail=ignore]{url}" for url in self.target_urls])
                cmd.extend(['-f', 'tee', tee_targets])
            else:
                cmd.extend(['-f', 'flv', primary_url])

            try:
                import tempfile
                log_path = Path(tempfile.gettempdir()) / f"ffmpeg_recorded_{self.session_id}.log"
                self.log_file = open(log_path, 'wb')

                self.process = subprocess.Popen(
                    cmd,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=self.log_file
                )

                self.is_active = True
                self.started_at = time.time()
                self.error_message = None

                self.monitor_thread = threading.Thread(target=self._monitor_stream, daemon=True)
                self.monitor_thread.start()

                logger.info(f"[RecordedRelay {self.session_id}] FFmpeg stream started for {self.video_path} to {primary_url.split('/')[:3]}")
                return True
            except Exception as e:
                self.error_message = str(e)
                logger.error(f"[RecordedRelay {self.session_id}] Failed to start: {e}", exc_info=True)
                self.is_active = False
                return False

    def _monitor_stream(self):
        while self.is_active and self.process:
            poll_code = self.process.poll()
            if poll_code is not None:
                logger.info(f"[RecordedRelay {self.session_id}] FFmpeg completed with returncode {poll_code}")
                break
            time.sleep(1.0)

        with self.lock:
            self.is_active = False
            if self.log_file and not self.log_file.closed:
                try:
                    self.log_file.close()
                except Exception:
                    pass
            if self.overlay_path and os.path.exists(self.overlay_path):
                try:
                    os.remove(self.overlay_path)
                except Exception:
                    pass

        try:
            from django.utils import timezone
            from app.models import LiveBroadcastSession
            LiveBroadcastSession.objects.filter(pk=self.session_id, status='live').update(
                status='ended',
                ended_at=timezone.now(),
                current_cue='Recorded broadcast playback completed.'
            )
        except Exception as e:
            logger.warning(f"[RecordedRelay {self.session_id}] DB status update failed: {e}")

    def stop(self):
        with self.lock:
            self.is_active = False
            if self.process:
                try:
                    self.process.terminate()
                    self.process.wait(timeout=2)
                except Exception:
                    try:
                        self.process.kill()
                    except Exception:
                        pass
                finally:
                    self.process = None

            if self.log_file and not self.log_file.closed:
                try:
                    self.log_file.close()
                except Exception:
                    pass

            if self.overlay_path and os.path.exists(self.overlay_path):
                try:
                    os.remove(self.overlay_path)
                except Exception:
                    pass


class StreamingRelayManager:
    _instance = None
    _lock = threading.Lock()

    def __new__(cls):
        with cls._lock:
            if cls._instance is None:
                cls._instance = super(StreamingRelayManager, cls).__new__(cls)
                cls._instance.sessions = {}
            return cls._instance

    def resolve_channel_for_area(self, district='', area_channel=None):
        """
        Resolves the exact streaming credentials object for the given area/district.
        Returns (credentials_obj, channel_display_name, is_fallback, error_message).
        """
        from app.models import LiveStreamSetting, AreaStreamSetting

        area_obj = area_channel
        clean_district = (district or '').strip()
        if area_obj is None and clean_district:
            area_obj = AreaStreamSetting.find_for_area(clean_district)

        if area_obj is not None:
            if not area_obj.is_active:
                return None, area_obj.channel_name, False, (
                    f"Live streaming for area '{area_obj.area_name}' is currently disabled in Stream Keys."
                )
            return area_obj, area_obj.channel_name, False, None

        default_setting = LiveStreamSetting.objects.first()
        has_any_area_channels = AreaStreamSetting.objects.exists()

        if clean_district and has_any_area_channels:
            if default_setting and getattr(default_setting, 'allow_default_fallback', False):
                return default_setting, "Main Default Channel (Fallback)", True, None
            return None, '', False, (
                f"No YouTube/Facebook stream key configured for area '{clean_district}'. "
                f"Please add '{clean_district}' in Social Media Stream Keys."
            )

        if not default_setting:
            return None, '', True, "No stream key configured. Please configure in Social Media Stream Keys."
        return default_setting, "Main Default Channel", True, None

    def _resolve_target_urls(self, destination='youtube', district='', area_channel=None):
        creds, channel_name, _is_fallback, err = self.resolve_channel_for_area(
            district=district,
            area_channel=area_channel
        )
        if err or not creds:
            return [], channel_name, err or "No stream key configured."

        urls = []
        dest_norm = (destination or 'youtube').strip().lower()
        both_targets = ('youtube_facebook', 'both')

        # YouTube endpoint
        if dest_norm in ('youtube',) + both_targets:
            yt_url = (getattr(creds, 'youtube_rtmp_url', '') or '').strip().rstrip('/')
            yt_key = (getattr(creds, 'youtube_stream_key', '') or '').strip()
            if yt_url and yt_key:
                urls.append(f"{yt_url}/{yt_key}")

        # Facebook endpoint
        if dest_norm in ('facebook',) + both_targets:
            fb_url = (getattr(creds, 'facebook_rtmp_url', '') or '').strip().rstrip('/')
            fb_key = (getattr(creds, 'facebook_stream_key', '') or '').strip()
            if fb_url and fb_key:
                urls.append(f"{fb_url}/{fb_key}")

        if not urls:
            scope = f"area '{district}'" if district and not _is_fallback else "this channel"
            return [], channel_name, f"No stream key configured for {destination} on {scope}."

        return urls, channel_name, None

    def _get_target_urls(self, destination='youtube', district='', area_channel=None):
        urls, _channel_name, _err = self._resolve_target_urls(
            destination=destination,
            district=district,
            area_channel=area_channel
        )
        return urls

    def start_session(self, session_id, destination='youtube', district='', area_channel=None):
        session_id = str(session_id)
        existing = self.sessions.pop(session_id, None)
        if existing:
            existing.stop()

        target_urls, _channel_name, err = self._resolve_target_urls(
            destination=destination,
            district=district,
            area_channel=area_channel
        )
        if not target_urls:
            logger.warning(f"No stream keys configured for destination '{destination}', district '{district}': {err}")
            return False, err or "No stream key configured. Please configure in Stream Keys (YT/FB)."

        relay = RelaySession(session_id, target_urls)
        self.sessions[session_id] = relay
        started = relay.start()
        return started, relay.error_message if not started else "Relay started"

    def start_recorded_session(self, session_id, video_path, destination='youtube', overlay_graphics=True, headline='', district='', reporter_name='', reporter_photo_path=None, area_channel=None):
        session_id = str(session_id)
        existing = self.sessions.pop(session_id, None)
        if existing:
            existing.stop()

        target_urls, _channel_name, err = self._resolve_target_urls(
            destination=destination,
            district=district,
            area_channel=area_channel
        )
        if not target_urls:
            return False, err or "No stream key configured. Please configure in Stream Keys (YT/FB)."

        relay = RecordedRelaySession(
            session_id=session_id,
            video_path=video_path,
            target_urls=target_urls,
            overlay_graphics=overlay_graphics,
            headline=headline,
            district=district,
            reporter_name=reporter_name,
            reporter_photo_path=reporter_photo_path
        )
        self.sessions[session_id] = relay
        started = relay.start()
        return started, relay.error_message if not started else "Recorded relay started"

    def write_chunk(self, session_id, chunk_bytes, destination='youtube', chunk_index=None, district='', area_channel=None):
        session_id = str(session_id)
        relay = self.sessions.get(session_id)
        if not relay:
            target_urls, _channel_name, err = self._resolve_target_urls(
                destination=destination,
                district=district,
                area_channel=area_channel
            )
            if not target_urls:
                return False, err or "No stream key configured for live streaming."
            relay = RelaySession(session_id, target_urls)
            self.sessions[session_id] = relay

        return relay.write_chunk(chunk_bytes, chunk_index=chunk_index)

    def stop_session(self, session_id):
        session_id = str(session_id)
        if hasattr(self, '_previews'):
            self._previews.pop(session_id, None)
        relay = self.sessions.pop(session_id, None)
        if relay:
            relay.stop()
            return True
        return False

    def update_preview(self, session_id, frame_b64):
        session_id = str(session_id)
        if not hasattr(self, '_previews'):
            self._previews = {}
        self._previews[session_id] = frame_b64
        relay = self.sessions.get(session_id)
        if relay:
            relay.latest_preview_frame = frame_b64
            relay.latest_preview_time = time.time()

    def get_preview(self, session_id):
        session_id = str(session_id)
        relay = self.sessions.get(session_id)
        if relay and relay.latest_preview_frame:
            return relay.latest_preview_frame
        if hasattr(self, '_previews'):
            return self._previews.get(session_id)
        return None

    def get_status(self, session_id):
        session_id = str(session_id)
        relay = self.sessions.get(session_id)
        if not relay:
            return {
                'active': False,
                'is_recorded': False,
                'chunks_received': 0,
                'bytes_relayed': 0,
                'ffmpeg_installed': bool(shutil.which('ffmpeg')),
                'error': None
            }
        is_rec = getattr(relay, 'is_recorded', False)
        elapsed = int(time.time() - relay.started_at) if (relay.started_at and relay.is_active) else 0
        return {
            'active': relay.is_active,
            'is_recorded': is_rec,
            'elapsed_seconds': elapsed,
            'chunks_received': getattr(relay, 'chunks_received', 0),
            'bytes_relayed': getattr(relay, 'bytes_relayed', 0),
            'ffmpeg_installed': bool(shutil.which('ffmpeg')),
            'error': relay.error_message
        }


# Global relay manager instance
relay_manager = StreamingRelayManager()
