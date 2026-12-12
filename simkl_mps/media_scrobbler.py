"""
Movie scrobbler module for Media Player Scrobbler for SIMKL.
Handles movie detection and scrobbling to SIMKL.
"""

import logging
import logging.handlers
import time
import json
import os
import re
import requests
import pathlib
from datetime import datetime, timezone
import threading
from collections import deque
from difflib import SequenceMatcher
from typing import Any, Dict
from requests.exceptions import RequestException

# Import necessary functions and libraries
from simkl_mps.simkl_api import (
    is_internet_connected,
    get_movie_details,
    get_show_details,
    search_file,
    add_to_history,
    search_movie,
    scrobble,
    get_playback_sessions,
    delete_playback,
    normalize_scrobble_min_progress
)
from simkl_mps.backlog_cleaner import BacklogCleaner
from simkl_mps.window_detection import (
    parse_movie_title,
    parse_filename_from_path,
    parse_media_title,
    is_video_player,
    split_media_path,
    media_path_basename,
    coerce_media_number,
)
from simkl_mps.media_cache import MediaCache
from simkl_mps.discord_rpc import DiscordRPCManager, is_generic_episode_title

logger = logging.getLogger(__name__)
try:
    import guessit
except ImportError:
    logger.error("The 'guessit' library is required for episode detection. Please install it: pip install guessit")
    guessit = None

from simkl_mps.utils.constants import PLAYING, PAUSED, STOPPED, DEFAULT_POLL_INTERVAL
from simkl_mps.config_manager import get_setting, DEFAULT_THRESHOLD, DEFAULT_MIN_REWATCH_WATCH_SECONDS
from simkl_mps.watch_history_manager import WatchHistoryManager
from simkl_mps.utils.path_filter import is_path_allowed, strip_windows_extended_prefix

class MediaScrobbler:
    """
    Handles the scrobbling of media (movies, episodes) to SIMKL.
    
    Features:
    - Detects media from player window titles and/or file paths
    - Works with or without player position/duration data
    - Uses time-based fallbacks when position/duration isn't available
    - Falls back to accumulated watch time when web interfaces aren't available
    - Supports multiple media types (movies, episodes, anime)
    """
    
    # Class constants
    MAX_BACKLOG_ATTEMPTS = 5  # Maximum retry attempts for backlog items
    SCROBBLE_MIN_INTERVAL = 2.5
    SCROBBLE_RETRY_INTERVAL = 20.0  # Simkl holds a 20s per-user scrobble lock; don't hammer it after a failure
    MOVIE_SEARCH_RETRY_INTERVAL = 60.0
    MIN_REPORT_WATCH_SECONDS = 30
    MIN_RESUME_PROGRESS = 2.0
    MAX_FILE_SEARCH_ATTEMPTS_PER_FILE = 3  # Automatic /search/file cycles before requiring tray retry
    MAX_FILE_SEARCH_VARIANTS = 4  # Extra normalized /search/file queries per cycle; the endpoint is for one-file lookups
    VALIDATED_MOVIE_SEARCH_SOURCE = "simkl_search_movie_validated"  # Cache source for title-checked movie matches

    def __init__(self, app_data_dir, client_id=None, access_token=None, testing_mode=False):
        self.app_data_dir = pathlib.Path(app_data_dir) # Ensure it's a Path object
        self.client_id = client_id
        self.access_token = access_token
        self.testing_mode = testing_mode
        self.currently_tracking = None
        self._scrobble_reported_state = None
        self._last_scrobble_attempt = 0.0
        self._scrobble_retry_after = 0.0
        self._pending_scrobble_seek = False
        self._last_reported_progress = None
        self._resume_done = False
        self._resume_sessions = None
        self.track_start_time = None
        self.notification_callback = None
        self._processing_backlog_items = set() # Tracks items currently being processed by process_backlog
        self._processing_lock = threading.Lock() # Lock for accessing _processing_backlog_items

        self.playback_log_path = self.app_data_dir / "playback_log.jsonl"

        self.backlog_cleaner = BacklogCleaner(
            app_data_dir=self.app_data_dir,
            backlog_file="backlog.json"
        )

        self.start_time = None
        self.last_update_time = None
        self.watch_time = 0
        self.state = STOPPED
        self.previous_state = STOPPED
        self._last_state_confirmed = True
        self.estimated_duration = None
        self.simkl_id = None
        self.movie_name = None # Official title from Simkl (movie title or show title)
        self.last_scrobble_time = 0
        self.media_cache = MediaCache(app_data_dir=self.app_data_dir)
        self.last_progress_check = 0
        self.completion_threshold = get_setting('watch_completion_threshold', DEFAULT_THRESHOLD)
        self._synced_history_keys = set()
        self._movie_search_retry_after = {}
        self.completed = False
        self.current_position_seconds = 0
        self.total_duration_seconds = None
        self.current_filepath = None # Store the last known filepath
        self.media_type = None # 'movie', 'episode' (from guessit), 'show', 'anime' (from simkl)
        self.season = None # Season number for episodes
        self.episode = None # Episode number for episodes
        self._season_guess_from_filename = None
        self._episode_guess_from_filename = None
        self.display_season = None
        self.display_episode = None
        self.last_backlog_attempt_time = {} # Track last offline sync attempt per item {cache_key: timestamp}
        self._last_connection_error_log = {} # Tracks last log time for player connection errors
        self._backlog_notification_throttle = {} # Track last notification time per item {item_key: timestamp}
        self._general_notification_throttle = {} # Track last notification time for general notifications {key: timestamp}
        self._file_search_attempts = {} # Track automatic /search/file cycles per file until user retries from tray
        self._file_search_attempts_lock = threading.Lock()

        self.playback_log_file = self.app_data_dir / 'playback_log.jsonl'
        self.playback_logger = logging.getLogger('PlaybackLogger')
        self.playback_logger.propagate = False

        if not self.playback_logger.hasHandlers():
            self.playback_logger.setLevel(logging.INFO)
            formatter = logging.Formatter('{"timestamp": "%(asctime)s", "level": "%(levelname)s", "message": "%(message)s"}')
            try:
                handler = logging.handlers.RotatingFileHandler(
                    self.playback_log_file, maxBytes=5*1024*1024, backupCount=3, encoding='utf-8'
                )
                handler.setFormatter(formatter)
                self.playback_logger.addHandler(handler)
                logger.info(f"Successfully configured PlaybackLogger handler for: {self.playback_log_file}")
            except Exception as e:
                logger.error(f"Failed to create RotatingFileHandler for PlaybackLogger at {self.playback_log_file}: {e}", exc_info=True)

        self._last_window_info = None # Store last window info for player integrations
        self._vlc_integration = None
        self._mpc_integration = None
        self._mpcqt_integration = None
        self._mpv_integration = None
        self._mpv_wrapper_integration = None
        self._potplayer_integration = None
        self.watch_history = WatchHistoryManager(self.app_data_dir) # Initialize watch history manager
        self._allow_dirs = get_setting('allow_dirs', [])
        self._deny_dirs = get_setting('deny_dirs', [])
        self._dir_filter_last_refresh = 0
        self._account_type = None # Cache for user account type ('free', 'pro', 'vip')
        self._account_settings_all = None # Cached /sync/activities settings timestamp
        self._last_account_settings_check = 0
        self._menu_refresh_callback = None
        self.discord_rpc = DiscordRPCManager(client_id=get_setting("discord_client_id", "1556713709462880316"))
        self._discord_reported_state = None
        self.poster_url = None
        self.year = None
        self.episode_title = None
        self._local_episode_title = None

    def _refresh_dir_filters(self, min_interval_seconds=60):
        """Refresh directory allow/deny lists periodically to avoid frequent disk I/O."""
        current_time = time.time()
        if current_time - self._dir_filter_last_refresh < min_interval_seconds:
            return
        self._allow_dirs = get_setting('allow_dirs', [])
        self._deny_dirs = get_setting('deny_dirs', [])
        self._dir_filter_last_refresh = current_time

    def signal_dir_filters_update(self):
        """Signal that directory filters have been updated and should be refreshed on the next check."""
        self._dir_filter_last_refresh = 0
        logger.info("Received signal to refresh directory filters.")

    def _refresh_account_type(self, force=False):
        """
        Refresh the cached account type from Simkl API.
        Uses /users/settings as the source of truth and only falls back to the network
        when the cache is empty or the caller explicitly requests a refresh.
        """
        if not self.client_id or not self.access_token:
            return None

        if self._account_type and not force:
            return self._account_type

        try:
            from simkl_mps.simkl_api import get_user_settings
            settings = get_user_settings(self.client_id, self.access_token)
            if settings:
                account = settings.get('account') if isinstance(settings.get('account'), dict) else {}
                account_type = account.get('type') or settings.get('account_type')
                if isinstance(account_type, str):
                    account_type = account_type.strip().lower()
                if account_type:
                    self._account_type = account_type
                    logger.info(f"Simkl account type refreshed: {self._account_type}")
                    try:
                        if self._menu_refresh_callback:
                            threading.Thread(target=self._menu_refresh_callback, daemon=True).start()
                    except Exception:
                        logger.debug("Failed to run menu refresh callback", exc_info=True)
                    return self._account_type
        except Exception as e:
            logger.error(f"Error refreshing account type from Simkl API: {e}")
        
        return self._account_type

    def refresh_account_type_if_needed(self, min_interval_seconds=300):
        """
        Refresh cached account type only when /sync/activities reports settings changes.
        This avoids polling while still allowing plan upgrades to take effect quickly.
        """
        if not self.client_id or not self.access_token:
            return self._account_type

        now = time.time()
        if now - self._last_account_settings_check < min_interval_seconds:
            return self._account_type
        self._last_account_settings_check = now

        try:
            from simkl_mps.simkl_api import get_activities, get_user_settings
            activities = get_activities(self.client_id, self.access_token)
            settings_all = None
            if activities:
                settings_all = activities.get('settings', {}).get('all')

            if not settings_all:
                return self._account_type

            if self._account_settings_all == settings_all and self._account_type:
                return self._account_type

            settings = get_user_settings(self.client_id, self.access_token, settings_all=settings_all)
            account_type = None
            if settings:
                account = settings.get('account') if isinstance(settings.get('account'), dict) else {}
                account_type = account.get('type') or settings.get('account_type')
                if isinstance(account_type, str):
                    account_type = account_type.strip().lower()
                self._account_settings_all = settings_all

            if account_type and account_type != self._account_type:
                self._account_type = account_type
                logger.info(f"Simkl account type updated from activities gate: {self._account_type}")
                try:
                    if self._menu_refresh_callback:
                        threading.Thread(target=self._menu_refresh_callback, daemon=True).start()
                except Exception:
                    logger.debug("Failed to run menu refresh callback", exc_info=True)

        except Exception as e:
            logger.debug(f"Account type refresh via activities failed: {e}")

        return self._account_type

    def is_pro_or_vip(self):
        """Check if the current user has a Pro or VIP account."""
        account_type = self._refresh_account_type()
        return account_type in ['pro', 'vip']

    def set_notification_callback(self, callback):
        """Set a callback function for notifications"""
        self.notification_callback = callback

    def set_menu_refresh_callback(self, callback):
        """Set a callback to be invoked when menu should refresh (e.g., account type changed)."""
        self._menu_refresh_callback = callback

    def clear_backlog_processing_state(self):
        """Clear the in-memory backlog processing state. Called when cache is cleared."""
        with self._processing_lock:
            items_cleared = len(self._processing_backlog_items)
            self._processing_backlog_items.clear()
            # Also clear notification throttles to allow fresh notifications after cache clear
            notification_items_cleared = len(self._backlog_notification_throttle)
            self._backlog_notification_throttle.clear()
            general_notification_items_cleared = len(self._general_notification_throttle)
            self._general_notification_throttle.clear()
            self._ensure_file_search_rate_limit_state()
            with self._file_search_attempts_lock:
                file_search_limits_cleared = len(self._file_search_attempts)
                self._file_search_attempts.clear()
            
            total_throttles_cleared = notification_items_cleared + general_notification_items_cleared
            if items_cleared > 0 or total_throttles_cleared > 0 or file_search_limits_cleared > 0:
                logger.info(f"Cleared {items_cleared} items from backlog processing state, {total_throttles_cleared} notification throttles, and {file_search_limits_cleared} file search limits")
            else:
                logger.debug("Backlog processing state and notification throttles were already empty")

    def _file_search_rate_limit_key(self, filepath):
        """Return a stable key for automatic /search/file attempts."""
        if not filepath:
            return None

        value = str(filepath).strip()
        if not value:
            return None

        # Separator/case-insensitive but never resolved against the CWD, so remote
        # Windows paths and backlog titles keep a stable key on any host.
        return value.replace('\\', '/').lower()

    def _ensure_file_search_rate_limit_state(self):
        if not hasattr(self, "_file_search_attempts"):
            self._file_search_attempts = {}
        if not hasattr(self, "_file_search_attempts_lock"):
            self._file_search_attempts_lock = threading.Lock()

    def clear_file_search_rate_limit(self, filepath=None):
        """Clear automatic /search/file suppression for one file, or all files."""
        self._ensure_file_search_rate_limit_state()
        with self._file_search_attempts_lock:
            if filepath:
                key = self._file_search_rate_limit_key(filepath)
                removed = bool(key and self._file_search_attempts.pop(key, None))
                if removed:
                    logger.info("Cleared Simkl file search rate limit for '%s'.", filepath)
                return removed

            cleared_count = len(self._file_search_attempts)
            self._file_search_attempts.clear()
            if cleared_count:
                logger.info("Cleared Simkl file search rate limits for %d file(s).", cleared_count)
            return bool(cleared_count)

    def _is_file_search_rate_limited(self, filepath):
        self._ensure_file_search_rate_limit_state()
        key = self._file_search_rate_limit_key(filepath)
        if not key:
            return False

        with self._file_search_attempts_lock:
            return bool(self._file_search_attempts.get(key, {}).get("blocked"))

    def _record_file_search_attempt(self, filepath):
        """Record one automatic file-search cycle and block future cycles at the limit."""
        self._ensure_file_search_rate_limit_state()
        key = self._file_search_rate_limit_key(filepath)
        if not key:
            return 0

        with self._file_search_attempts_lock:
            state = self._file_search_attempts.setdefault(key, {"count": 0, "blocked": False})
            state["count"] = int(state.get("count", 0)) + 1
            state["last_attempt"] = time.time()
            if state["count"] >= self.MAX_FILE_SEARCH_ATTEMPTS_PER_FILE:
                state["blocked"] = True
                logger.warning(
                    "Automatic Simkl file search limit reached for '%s' (%d/%d). Future automatic searches will be skipped until tray retry.",
                    filepath,
                    state["count"],
                    self.MAX_FILE_SEARCH_ATTEMPTS_PER_FILE,
                )
            else:
                logger.debug(
                    "Recorded automatic Simkl file search attempt %d/%d for '%s'.",
                    state["count"],
                    self.MAX_FILE_SEARCH_ATTEMPTS_PER_FILE,
                    filepath,
                )
            return state["count"]

    def _skip_rate_limited_file_search(self, filepath):
        filename = media_path_basename(filepath) if filepath else "this file"
        filename = filename or str(filepath)
        # Unidentified items are re-checked on every poll; only warn once per blocked file.
        self._ensure_file_search_rate_limit_state()
        key = self._file_search_rate_limit_key(filepath)
        with self._file_search_attempts_lock:
            state = self._file_search_attempts.get(key) if key else None
            first_skip = bool(state) and not state.get("skip_logged")
            if state:
                state["skip_logged"] = True
        log = logger.warning if first_skip else logger.debug
        log(
            "Skipping automatic Simkl file search for '%s': per-file search limit exceeded; use tray retry to try again.",
            filepath,
        )
        self._send_throttled_notification(
            f"file_search_rate_limited:{self._file_search_rate_limit_key(filepath) or filename}",
            "Simkl File Search Paused",
            f"Skipping '{filename}' until Retry Last Scrobble is used.",
            throttle_minutes=60,
            online_only=True,
        )

    def _send_notification(self, title, message, online_only=False, offline_only=False, critical=False):
        """
        Safely sends a notification if the callback is set, respecting online/offline constraints.

        Args:
            title: Notification title
            message: Notification message
            online_only: Only send when internet is connected
            offline_only: Only send when offline
            critical: If True, always send regardless of user's disable_notifications setting

        Returns:
            bool: True if the notification was dispatched to the callback.
        """
        if not self.notification_callback:
            logger.debug(f"Notification '{title}' skipped (no callback set).")
            return False

        # Check if notifications are disabled for non-critical notifications
        if not critical and get_setting('disable_notifications', False):
            logger.debug(f"Notification '{title}' suppressed (disable_notifications setting is True).")
            return False
        
        connected = is_internet_connected()
        if (online_only and not connected) or \
           (offline_only and connected):
            logger.debug(f"Notification '{title}' suppressed (Online: {connected}, Constraint: online_only={online_only}, offline_only={offline_only}).")
            return False

        try:
            self.notification_callback(title, message)
            logger.debug(f"Sent notification: '{title}'")
            return True
        except Exception as e:
            logger.error(f"Failed to send notification '{title}': {e}", exc_info=True)
            return False

    def _send_throttled_notification(self, notification_key, title, message, throttle_minutes=30, _throttle_dict=None, **kwargs):
        """
        Sends a notification with throttling to prevent spam.
        Only sends a notification if enough time has passed since the last notification for this key.
        
        Args:
            notification_key (str): The unique key for this type of notification
            title (str): Notification title
            message (str): Notification message
            throttle_minutes (int): Minutes to wait between notifications for the same key
            _throttle_dict (dict, optional): The throttle dictionary to use. Defaults to general notifications.
            **kwargs: Additional arguments to pass to _send_notification
        """
        throttle_dict = _throttle_dict if _throttle_dict is not None else self._general_notification_throttle
        current_time = time.time()
        last_notification_time = throttle_dict.get(notification_key, 0)
        throttle_seconds = throttle_minutes * 60
        
        if current_time - last_notification_time >= throttle_seconds:
            sent = self._send_notification(title, message, **kwargs)
            if sent:
                throttle_dict[notification_key] = current_time
                logger.debug(f"Sent throttled notification for key '{notification_key}'")
            else:
                logger.debug(f"Throttled notification suppressed; throttle not updated for key '{notification_key}'")
        else:
            logger.debug(f"Notification throttled for key '{notification_key}' (last sent {(current_time - last_notification_time)/60:.1f} minutes ago)")

    def _send_throttled_backlog_notification(self, item_key, title, message, throttle_minutes=30):
        """
        Sends a notification for backlog sync errors with throttling to prevent spam.
        Only sends a notification if enough time has passed since the last notification for this item.
        
        Args:
            item_key (str): The unique key for the backlog item
            title (str): Notification title
            message (str): Notification message
            throttle_minutes (int): Minutes to wait between notifications for the same item
        """
        self._send_throttled_notification(
            item_key,
            title,
            message,
            throttle_minutes=throttle_minutes,
            _throttle_dict=self._backlog_notification_throttle
        )

    def _log_playback_event(self, event_type, extra_data=None):
        """Logs a structured playback event to the playback log file."""
        log_entry = {
            "event": event_type,
            "movie_title_raw": self.currently_tracking,
            "movie_name_simkl": self.movie_name,
            "simkl_id": self.simkl_id,
            "media_type": self.media_type,
            "season": self.season,
            "episode": self.episode,
            "state": self.state,
            "watch_time_accumulated_seconds": round(self.watch_time, 2),
            "current_position_seconds": self.current_position_seconds,
            "total_duration_seconds": self.total_duration_seconds,
            "estimated_duration_seconds": self.estimated_duration,
            "completion_percent_accumulated": self._calculate_percentage(use_accumulated=True),
            "completion_percent_position": self._calculate_percentage(use_position=True),
            "is_complete_flag": self.completed,
            "filepath": self.current_filepath,
        }
        if extra_data:
            log_entry.update(extra_data)

        try:
            self.playback_logger.info(json.dumps(log_entry))
        except Exception as e:
            logger.error(f"Failed to log playback event: {e} - Data: {log_entry}", exc_info=True)


    def _get_player_integration(self, process_name_lower):
        """Lazy-loads and returns the appropriate player integration module."""
        if 'vlc' in process_name_lower:
            if not self._vlc_integration:
                from simkl_mps.players import VLCIntegration
                self._vlc_integration = VLCIntegration()
            return self._vlc_integration
            
        # MPC-HC/BE support (Windows only)
        if any(p in process_name_lower for p in ['mpc-hc.exe', 'mpc-hc64.exe', 'mpc-be.exe', 'mpc-be64.exe']):
            if not self._mpc_integration:
                from simkl_mps.players.mpc import MPCIntegration
                self._mpc_integration = MPCIntegration()
            return self._mpc_integration
            
        # MPC-QT support
        if 'mpc-qt' in process_name_lower:
            if not self._mpcqt_integration:
                from simkl_mps.players.mpcqt import MPCQTIntegration
                self._mpcqt_integration = MPCQTIntegration()
            return self._mpcqt_integration
            
        # MPV support
        if 'mpv' in process_name_lower: # Covers standalone mpv
            if not self._mpv_integration:
                from simkl_mps.players.mpv import MPVIntegration
                self._mpv_integration = MPVIntegration()
            return self._mpv_integration
        
        # PotPlayer support (Windows only)
        if any(p in process_name_lower for p in ['potplayer', 'potplayermini', 'potplayermini64']):
            if not self._potplayer_integration:
                from simkl_mps.players.potplayer import PotPlayerIntegration
                self._potplayer_integration = PotPlayerIntegration()
            return self._potplayer_integration
        
        # MPV Wrapper support (must be checked after standalone mpv)
        if not self._mpv_wrapper_integration:
            from simkl_mps.players.mpv_wrappers import MPVWrapperIntegration
            self._mpv_wrapper_integration = MPVWrapperIntegration()
            
        if self._mpv_wrapper_integration and self._mpv_wrapper_integration.is_mpv_wrapper(process_name_lower):
            return self._mpv_wrapper_integration
            
        # Unsupported players: Windows Media Player, QuickTime, and other players
        # that don't support getting position/duration data
        return None
        
    def get_player_position_duration(self, process_name):
        """
        Get current position and total duration from supported media players.
        Returns None, None if not available, but logs connection failures only periodically.
        """
        position, duration = None, None
        if not process_name:
            return None, None
            
        process_name_lower = process_name.lower()
        integration = self._get_player_integration(process_name_lower)

        if integration:
            try:
                player_name = integration.__class__.__name__.replace("Integration", "")
                logger.debug(f"{player_name} detected: {process_name}")
                position, duration = integration.get_position_duration(process_name)
                if position is not None and duration is not None:
                    if isinstance(position, (int, float)) and isinstance(duration, (int, float)) and duration > 0 and position >= 0:
                        position = min(position, duration) # Cap position at duration
                        logger.debug(f"Retrieved from {player_name}: pos={position:.2f}s, dur={duration:.2f}s")
                        return round(position, 2), round(duration, 2)
                    else:
                        logger.debug(f"Invalid pos/dur from {player_name}: pos={position}, dur={duration}")
                else:
                    logger.debug(f"{player_name} integration couldn't get position/duration.")
            except requests.RequestException as e:
                # Connection errors during player shutdown are expected (debug level)
                logger.debug(f"Could not connect to {process_name} web interface. Error: {e}")
                # Only log warnings and notify for persistent connection issues (throttled to once per 5 minutes)
                now = time.time()
                last_log_time = self._last_connection_error_log.get(process_name, 0)
                if now - last_log_time > 300:  # Notify at most once per 5 minutes per player
                    logger.warning(f"Persistent connection issue with {process_name} web interface. {str(e)[:100]}")
                    self._last_connection_error_log[process_name] = now
            except Exception as e:
                logger.error(f"Error getting pos/dur from {process_name} ({getattr(integration, '__class__', type(integration)).__name__}): {e}", exc_info=True)
        return None, None


    def get_current_filepath(self, process_name):
        """
        Get the current filepath of the media being played from player integrations.
        """
        if not process_name:
            return None
        
        process_name_lower = process_name.lower()
        integration = self._get_player_integration(process_name_lower)
        
        if integration and hasattr(integration, 'get_current_filepath'):            
            try:
                filepath = integration.get_current_filepath(process_name)
                if filepath:
                    filepath = strip_windows_extended_prefix(filepath)
                    player_name = integration.__class__.__name__.replace("Integration", "")
                    logger.debug(f"Retrieved filepath from {player_name}: {filepath}")
                    return filepath
            except requests.RequestException as e:
                # Connection errors during player shutdown are expected (debug level)
                logger.debug(f"Could not connect to {process_name} web interface for filepath. Error: {e}")
                # Only log warnings and notify for persistent connection issues (throttled to once per 5 minutes)
                now = time.time()
                last_log_time = self._last_connection_error_log.get(process_name, 0)
                if now - last_log_time > 300:  # Notify at most once per 5 minutes per player
                    logger.warning(f"Persistent connection issue with {process_name} web interface. {str(e)[:100]}")
                    self._last_connection_error_log[process_name] = now
            except Exception as e:
                logger.error(f"Error getting filepath from {process_name} ({integration.__class__.__name__}): {e}", exc_info=True)
        return None

    def set_credentials(self, client_id, access_token, account_type=None, settings_all=None):
        """Set API credentials"""
        self.client_id = client_id
        self.access_token = access_token
        if account_type:
            self._account_type = account_type.strip().lower() if isinstance(account_type, str) else account_type
        if settings_all is not None:
            self._account_settings_all = settings_all
        if not self._account_type and self.client_id and self.access_token and not self.testing_mode:
            self._refresh_account_type(force=True)

    def process_window(self, window_info):
        """Process the current window and update scrobbling state (advanced tracking only, no window title parsing)."""
        self._last_window_info = window_info

        process_name = window_info.get('process_name')
        if not process_name:
            if self.currently_tracking:
                logger.info("Media playback ended: Player closed or changed focus.")
                self.stop_tracking()
            return None

        process_name_lower = process_name.lower()
        integration = self._get_player_integration(process_name_lower)
        if not integration or not hasattr(integration, 'get_current_filepath'):
            # Not a supported player for advanced tracking
            if self.currently_tracking:
                logger.info("Media playback ended: Unsupported player or player closed.")
                self.stop_tracking()
            return None

        filepath = self.get_current_filepath(process_name)
        if not filepath:
            if self.currently_tracking:
                logger.info("Media playback ended: No file detected from supported player.")
                self.stop_tracking()
            return None

        self._refresh_dir_filters()
        if not is_path_allowed(filepath, self._allow_dirs, self._deny_dirs):
            logger.info("Filepath excluded by directory filters: '%s'", filepath)
            if self.currently_tracking:
                self.stop_tracking()
            return None

        # Detect media switches even when guessit returns identical titles (e.g., sequential episodes)
        if self.currently_tracking and self.current_filepath and filepath:
            if self._has_media_file_changed(self.current_filepath, filepath):
                logger.info(
                    "Media change detected via filepath switch: '%s' -> '%s'. Resetting tracking for new item.",
                    self.current_filepath,
                    filepath
                )
                self.stop_tracking()

        detected_title = parse_filename_from_path(filepath)
        detection_source = "filename"
        detection_details = os.path.basename(filepath)

        identified_type_guessit = 'movie' # Default assumption
        guessit_info = None
        string_to_parse_with_guessit = os.path.basename(filepath)

        if string_to_parse_with_guessit and guessit:
            try:
                logger.debug(f"Attempting to parse with guessit: '{string_to_parse_with_guessit}'")
                current_guessit_info = guessit.guessit(string_to_parse_with_guessit)
                guessit_info = current_guessit_info # Store full info from guessit
                identified_type_guessit = current_guessit_info.get('type', 'movie')
                logger.debug(f"Guessit identified: '{identified_type_guessit}' from '{string_to_parse_with_guessit}'. Info: {guessit_info}")
            except Exception as e:
                logger.warning(f"Guessit failed to parse '{string_to_parse_with_guessit}': {e}")
        elif not guessit:
            logger.debug("Guessit library not available. Skipping extended guessit parsing.")

        if self.currently_tracking and self.currently_tracking != detected_title:
            logger.info(f"Media change detected: '{detected_title}' now playing (was '{self.currently_tracking}').")
            self.stop_tracking()

        if not self.currently_tracking:
            log_prefix = f"Detected {identified_type_guessit}"
            logger.info(f"{log_prefix} from filename: '{detected_title}' (from: {detection_details})")
            self._start_new_media_item(detected_title, filepath, identified_type_guessit, guessit_info)

        self._update_tracking(window_info) # Update tracking state, position, etc.

        return {
            "title": detected_title, # Raw detected title
            "simkl_id": self.simkl_id,
            "movie_name": self.movie_name, # Simkl official title
            "source": detection_source,
            "detection_details": detection_details
        }

    @staticmethod
    def _has_media_file_changed(previous_filepath, current_filepath):
        """Case-insensitive comparison of media filenames to detect switches within the same player."""
        if not previous_filepath or not current_filepath:
            return False

        prev_name = os.path.basename(previous_filepath).lower()
        curr_name = os.path.basename(current_filepath).lower()
        return prev_name != curr_name

    # Words a filename may carry around the real title without naming a different work.
    _TITLE_NOISE_WORDS = {
        "extended", "directors", "director", "cut", "edition", "remastered", "unrated",
        "uncut", "theatrical", "imax", "special", "final", "version", "collectors",
        "anniversary", "restored", "redux", "complete", "uncensored",
    }
    _SEQUEL_NUMBER_RE = re.compile(r'^(?:\d+|i{1,3}|iv|vi{0,3}|ix|x)$')

    @staticmethod
    def _title_match_key(value):
        if not value:
            return ""
        # Only strip a release year written as "(2019)"/"[2019]": bare numbers can be the
        # title itself ("1917", "Blade Runner 2049").
        key = re.sub(r'[\(\[]\s*(19\d{2}|20\d{2})\s*[\)\]]', ' ', str(value).lower())
        key = key.replace("&", " and ")
        key = re.sub(r"['’]", '', key)
        key = re.sub(r'[^a-z0-9]+', ' ', key).strip()
        key = re.sub(r'^(the|a|an)\s+', '', key)
        return re.sub(r'\s+', ' ', key)

    @classmethod
    def _titles_are_compatible(cls, expected_title, actual_title):
        expected_key = cls._title_match_key(expected_title)
        actual_key = cls._title_match_key(actual_title)

        if not expected_key or not actual_key:
            return True
        if expected_key == actual_key:
            return True

        expected_words = expected_key.split()
        actual_words = actual_key.split()
        # A differing sequel/part number means a different work ("Spider Man" vs "Spider Man 2").
        expected_numbers = {w for w in expected_words if cls._SEQUEL_NUMBER_RE.match(w)}
        actual_numbers = {w for w in actual_words if cls._SEQUEL_NUMBER_RE.match(w)}
        if expected_numbers != actual_numbers:
            return False

        # Filename carries extra edition words around the real title.
        for start in range(len(expected_words) - len(actual_words) + 1):
            if expected_words[start:start + len(actual_words)] == actual_words:
                extra = expected_words[:start] + expected_words[start + len(actual_words):]
                if extra and all(word in cls._TITLE_NOISE_WORDS for word in extra):
                    return True
                break

        return SequenceMatcher(None, expected_key, actual_key).ratio() >= 0.86

    @staticmethod
    def _alternate_titles(media_item):
        """Collect the display and localized/alternate titles Simkl matched the search on."""
        if not isinstance(media_item, dict):
            return []
        titles = [media_item.get("title"), media_item.get("title_en"), media_item.get("title_romaji")]
        all_titles = media_item.get("all_titles") or []
        if isinstance(all_titles, (list, tuple)):
            for entry in all_titles:
                titles.append(entry.get("title") if isinstance(entry, dict) else entry)
        return [title for title in titles if isinstance(title, str) and title.strip()]

    @staticmethod
    def _year_from_title_text(value):
        match = re.search(r'[\(\[]\s*(19\d{2}|20\d{2})\s*[\)\]]', str(value or ""))
        return int(match.group(1)) if match else None

    def _expected_media_info_from_filepath(self, filepath, guessit_info=None):
        expected = {}

        if filepath:
            try:
                expected = parse_media_title(media_path_basename(filepath) or str(filepath)) or {}
            except Exception:
                logger.debug("Could not parse expected media info from filepath.", exc_info=True)

            # Folder years are only a hint for movies: episode folders often carry a
            # season/air year ("Show (2005)/Season 13 (2021)") that differs from the
            # show year Simkl returns, which would wrongly reject a correct match.
            if isinstance(expected, dict) and "year" not in expected and expected.get("type") != "episode":
                year = self._year_from_path_context(filepath)
                if year is not None:
                    expected["year"] = year

        if not expected and guessit_info:
            expected = {
                "title": guessit_info.get("title"),
                "type": guessit_info.get("type"),
                "season": guessit_info.get("season"),
                "episode": guessit_info.get("episode"),
            }

        if isinstance(expected, dict):
            expected = dict(expected)
            for field in ("season", "episode", "year"):
                if field in expected:
                    expected[field] = coerce_media_number(expected[field])
        else:
            expected = {}

        return expected

    @staticmethod
    def _year_from_path_context(filepath):
        if not filepath:
            return None

        current_year = datetime.now().year
        for part in reversed(split_media_path(filepath)[:-1]):
            for match in re.finditer(r'\b(19\d{2}|20\d{2})\b', part):
                year = int(match.group(1))
                if 1900 <= year <= current_year + 3:
                    return year
        return None

    @staticmethod
    def _simkl_file_media_item(result):
        return (result or {}).get("show") or (result or {}).get("movie") or {}

    @staticmethod
    def _simkl_file_episode_item(result):
        return (result or {}).get("episode") or {}

    def _file_search_result_has_expected_episode_context(self, result, filepath, guessit_info=None):
        expected = self._expected_media_info_from_filepath(filepath, guessit_info)
        expected_episode = expected.get("episode")
        # Absolute-numbered files ("Show - 1071") have no season; Simkl may map them
        # onto its own season numbering, so only an explicit SxxEyy is enforced.
        if expected_episode is None or expected.get("season") is None:
            return True

        episode_details = self._simkl_file_episode_item(result)
        return coerce_media_number(episode_details.get("episode")) == expected_episode

    def _file_search_result_matches_expected_year(self, result, filepath, guessit_info=None):
        expected = self._expected_media_info_from_filepath(filepath, guessit_info)
        expected_year = expected.get("year")
        if expected_year is None:
            return True

        media_item = self._simkl_file_media_item(result)
        result_year = media_item.get("year")
        return result_year in (None, 0, expected_year)

    def _file_search_result_is_preferred(self, result, filepath, guessit_info=None):
        return (
            self._simkl_file_result_matches_expected(result, filepath, guessit_info)
            and self._file_search_result_matches_expected_year(result, filepath, guessit_info)
            and self._file_search_result_has_expected_episode_context(result, filepath, guessit_info)
        )

    def _simkl_file_result_matches_expected(self, result, filepath, guessit_info=None):
        """Accept structurally valid /search/file results.

        Simkl's file endpoint is the source of truth for shows/anime in this
        app. Filename parsing is still used later to fill missing episode
        context, but it should not reject a file-search match.
        """
        if not result:
            return False

        media_item = result.get("show") or result.get("movie")
        if not media_item:
            return False

        ids = media_item.get("ids") or {}
        return bool(ids.get("simkl") or ids.get("simkl_id"))

    def _add_filename_episode_context_to_result(self, result, filepath=None, guessit_info=None):
        """Fill missing S/E on Simkl /search/file result from the filename."""
        if not result or "show" not in result:
            return result

        expected = self._expected_media_info_from_filepath(filepath, guessit_info)
        expected_season = expected.get("season")
        expected_episode = expected.get("episode")

        if expected_season is None and expected_episode is None:
            return result

        normalized = dict(result)
        episode_details = dict(normalized.get("episode") or {})
        if expected_season is not None and episode_details.get("season") is None:
            episode_details["season"] = expected_season
        if expected_episode is not None and episode_details.get("episode") is None:
            episode_details["episode"] = expected_episode

        normalized["episode"] = episode_details
        return normalized

    def _simkl_movie_result_matches_title(self, result, title_to_search):
        if not result:
            return False

        media_item = None
        if isinstance(result, dict):
            media_item = result.get("movie") or (result if result.get("type") == "movie" else None)
        elif isinstance(result, list) and result:
            first_result = result[0]
            media_item = first_result.get("movie") if isinstance(first_result, dict) else None
            if media_item is None and isinstance(first_result, dict) and first_result.get("type") == "movie":
                media_item = first_result

        candidate_titles = self._alternate_titles(media_item)
        if not candidate_titles:
            return True
        if any(self._titles_are_compatible(title_to_search, title) for title in candidate_titles):
            return True

        # A shared release year cannot establish identity: unrelated movies are
        # released in the same year. Localized matches need a matching alias above.
        logger.warning(
            "Rejecting Simkl movie title match for '%s': got '%s'.",
            title_to_search,
            candidate_titles[0],
        )
        return False

    def _cached_info_matches_expected(self, cached_info, filepath=None, raw_title=None, guessit_info=None):
        """Return False for stale cache entries that conflict with the filename parse."""
        if not cached_info:
            return False

        expected = self._expected_media_info_from_filepath(filepath, guessit_info)
        if not expected and raw_title:
            try:
                expected = parse_media_title(raw_title) or {}
            except Exception:
                logger.debug("Could not parse expected media info from raw title.", exc_info=True)

        expected_title = expected.get("title")
        expected_type = expected.get("type")
        expected_year = expected.get("year")
        cached_title = cached_info.get("movie_name") or cached_info.get("title")
        cached_type = cached_info.get("type")
        cached_year = cached_info.get("year")

        source = cached_info.get("source") or ""
        if source.startswith("simkl_search_file"):
            if expected_year is not None and cached_year not in (None, 0, expected_year):
                logger.warning(
                    "Ignoring stale file-search cache entry for '%s': expected year %s, cached year %s.",
                    expected.get("title") or raw_title or filepath,
                    expected_year,
                    cached_year,
                )
                return False
            return True

        title_conflict = (
            expected_title
            and cached_title
            and source != self.VALIDATED_MOVIE_SEARCH_SOURCE
            and not self._titles_are_compatible(expected_title, cached_title)
            # Localized Simkl title cached for a filename with the same release year.
            and not (expected_year and coerce_media_number(cached_year) == expected_year)
        )
        if title_conflict:
            logger.warning(
                "Ignoring stale cache entry: expected title '%s', cached title '%s'.",
                expected_title,
                cached_title,
            )
            return False

        if expected_type == "episode":
            if cached_type not in ["show", "anime", "episode"]:
                logger.warning(
                    "Ignoring stale cache entry for '%s': expected episode, cached type '%s'.",
                    expected_title or raw_title or filepath,
                    cached_type,
                )
                return False

            expected_season = expected.get("season")
            expected_episode = expected.get("episode")
            cached_season = cached_info.get("season")
            cached_episode = cached_info.get("episode")

            if expected_season is not None and cached_season != expected_season:
                logger.warning(
                    "Ignoring stale cache entry for '%s': expected season %s, cached season %s.",
                    expected_title or raw_title or filepath,
                    expected_season,
                    cached_season,
                )
                return False

            if expected_episode is not None and cached_episode != expected_episode:
                logger.warning(
                    "Ignoring stale cache entry for '%s': expected episode %s, cached episode %s.",
                    expected_title or raw_title or filepath,
                    expected_episode,
                    cached_episode,
                )
                return False

        return True

    def _add_filename_episode_context_to_cached_info(self, cached_info, filepath=None, raw_title=None, guessit_info=None):
        if not cached_info or cached_info.get("type") not in ["show", "anime", "episode"]:
            return cached_info

        expected = self._expected_media_info_from_filepath(filepath, guessit_info)
        if not expected and raw_title:
            expected = parse_media_title(raw_title) or {}

        enriched = dict(cached_info)
        if expected.get("season") is not None and enriched.get("season") is None:
            enriched["season"] = expected.get("season")
        if expected.get("episode") is not None and enriched.get("episode") is None:
            enriched["episode"] = expected.get("episode")
        return enriched

    def _get_valid_cached_info(self, cache_key, filepath=None, raw_title=None, guessit_info=None):
        cached_info = self.media_cache.get(cache_key)
        if not (cached_info and cached_info.get('simkl_id') and not str(cached_info.get('simkl_id')).startswith("temp_")):
            return None

        if self._cached_info_matches_expected(cached_info, filepath=filepath, raw_title=raw_title, guessit_info=guessit_info):
            return self._add_filename_episode_context_to_cached_info(
                cached_info,
                filepath=filepath,
                raw_title=raw_title,
                guessit_info=guessit_info,
            )

        logger.warning("Removing stale cache entry for key '%s'.", cache_key)
        self.media_cache.remove(cache_key)
        return None

    def _file_search_variant_candidates(self, filepath, guessit_info=None, include_original=True):
        expected = self._expected_media_info_from_filepath(filepath, guessit_info)
        title = expected.get("title")
        episode = expected.get("episode")
        season = expected.get("season")
        year = expected.get("year")

        candidates = []
        if filepath:
            basename = media_path_basename(filepath)
            if basename and basename != filepath:
                candidates.append(basename)

        # Values are already coerced to int/None, so multi-episode lists or junk strings
        # from guessit can't break the formatting below.
        if title:
            if episode is not None:
                if season is not None:
                    sxe = f"S{season:02d}E{episode:02d}"
                    if year:
                        candidates.append(f"{title}.{year}.{sxe}.mkv")
                    candidates.append(f"{title}.{sxe}.mkv")
                    candidates.append(f"{title} {sxe}.mkv")
                    candidates.append(f"{title}.{season}x{episode:02d}.mkv")
                    if year:
                        candidates.append(f"{title} {year} {sxe}.mkv")
                else:
                    candidates.append(f"{title}.{episode}.mkv")
                    candidates.append(f"{title} E{episode:02d}.mkv")
            else:
                if year:
                    candidates.append(f"{title}.{year}.mkv")
                    candidates.append(f"{title} {year}.mkv")
                candidates.append(f"{title}.mkv")

        unique_candidates = []
        seen = {str(filepath).lower()} if filepath else set()
        for candidate in candidates:
            key = candidate.lower()
            if key not in seen:
                seen.add(key)
                unique_candidates.append(candidate)
        # /search/file is meant for one-file lookups; bound the extra queries per cycle.
        unique_candidates = unique_candidates[:self.MAX_FILE_SEARCH_VARIANTS]
        if filepath and include_original:
            unique_candidates.insert(0, filepath)
        return unique_candidates

    def _identify_media_with_file_search_variants(self, filepath, guessit_info=None, cache_key_override=None, include_original=True):
        for candidate in self._file_search_variant_candidates(filepath, guessit_info, include_original=include_original):
            logger.info("Trying Simkl file search variant: '%s'", candidate)
            result = search_file(candidate, self.client_id)
            if result and self._file_search_result_is_preferred(result, filepath or candidate, guessit_info):
                cache_key = cache_key_override or (os.path.basename(filepath).lower() if filepath else candidate.lower())
                logger.info("Simkl file search variant produced a preferred result for '%s'.", candidate)
                self._process_simkl_search_result(result, filepath or candidate, cache_key, "simkl_search_file_variant")
                self.clear_file_search_rate_limit(filepath or candidate)
                return True
        return False

    def _start_new_media_item(self, raw_title, filepath, initial_media_type_guess, guessit_info=None):
        """Starts tracking a new media item, sets initial state, and attempts identification."""
        if not raw_title or raw_title.lower() in ["audio", "video", "media", "no file"]:
            logger.info(f"Ignoring generic title for tracking: '{raw_title}'")
            return

        logger.info(f"Starting media tracking for raw title: '{raw_title}'")
        self._synced_history_keys = set()
        self._movie_search_retry_after = {}
        self.currently_tracking = raw_title # Store raw title
        self.current_filepath = filepath
        self.start_time = time.time()
        self.last_update_time = self.start_time
        self.watch_time = 0
        self.state = PLAYING
        self.previous_state = STOPPED
        self._last_state_confirmed = True
        self.completed = False
        self.current_position_seconds = 0
        self.total_duration_seconds = None # Will be updated by player or API
        self.estimated_duration = None
        self._scrobble_reported_state = None
        self._last_scrobble_attempt = 0.0
        self._scrobble_retry_after = 0.0
        self._pending_scrobble_seek = False
        self._last_reported_progress = None
        self._resume_done = False
        self._resume_sessions = None

        # Reset Simkl-specific details for the new item
        self.simkl_id = None
        self.movie_name = None # Official Simkl title
        self.media_type = initial_media_type_guess # Initial guess, will be refined by Simkl
        self.season = None
        self.episode = None
        self._season_guess_from_filename = None
        self._episode_guess_from_filename = None
        self.display_season = None
        self.display_episode = None
        self.episode_title = None
        self._local_episode_title = None

        if guessit_info and isinstance(guessit_info, dict):
            self._season_guess_from_filename = guessit_info.get('season')
            self._episode_guess_from_filename = guessit_info.get('episode')
            self.display_season = self._season_guess_from_filename
            self.display_episode = self._episode_guess_from_filename
            raw_ep_title = guessit_info.get('episode_title')
            if raw_ep_title and isinstance(raw_ep_title, str):
                cleaned_ep_title = raw_ep_title.strip()
                if not is_generic_episode_title(cleaned_ep_title):
                    self._local_episode_title = cleaned_ep_title
                    self.episode_title = cleaned_ep_title

        self._derive_display_season_episode()

        self._send_notification("Tracking Started", f"Tracking: '{raw_title}'", offline_only=True)

        # Attempt initial identification
        cache_key = os.path.basename(filepath).lower() if filepath else raw_title.lower()
        cached_info = self._get_valid_cached_info(cache_key, filepath=filepath, raw_title=raw_title, guessit_info=guessit_info)

        if cached_info:
            logger.info(f"Found cached Simkl info for '{raw_title}': ID {cached_info['simkl_id']}")
            self._apply_cached_info_to_state(cached_info)
        elif is_internet_connected():
            if initial_media_type_guess == 'episode' and filepath:
                logger.info(f"Attempting Simkl file search for episode: '{raw_title}' from '{filepath}'")
                self._identify_media_from_filepath(filepath, guessit_info)
            elif initial_media_type_guess == 'movie':
                logger.info(f"Attempting Simkl movie title search for: '{raw_title}'")
                self._identify_movie(raw_title) # Pass raw_title for movie search
            # If neither, it will be attempted in _update_tracking if still unidentified
        else: # Offline
            logger.info(f"Offline: Media identification deferred for '{raw_title}'. Will use guessit/filename info if available.")
            if filepath: # Only cache if we have a filepath
                self._cache_initial_offline_info(raw_title, filepath, initial_media_type_guess, guessit_info)
            else:
                logger.info("Offline: Cannot cache basic info - filepath not available.")


    def _derive_display_season_episode(self):
        """Determine display season/episode values using filename guesses when API returns generic numbering."""
        season_display = self.display_season if self.display_season is not None else self.season
        episode_display = self.display_episode if self.display_episode is not None else self.episode

        if self._season_guess_from_filename is not None:
            guess = self._season_guess_from_filename
            if isinstance(guess, int):
                if season_display is None or (isinstance(season_display, int) and season_display in (0, 1) and guess > 1):
                    season_display = guess
            else:
                if season_display is None:
                    season_display = guess

        if self._episode_guess_from_filename is not None:
            if episode_display is None or episode_display == self.episode:
                episode_display = self._episode_guess_from_filename

        self.display_season = season_display
        self.display_episode = episode_display

    def _build_episode_display_suffix(self):
        """Return a formatted suffix (e.g., ' S03E05') for display purposes."""
        if self.media_type in ['show', 'anime']:
            season_val = self.display_season if self.display_season is not None else self.season
            episode_val = self.display_episode if self.display_episode is not None else self.episode
            parts = []

            if season_val is not None:
                if isinstance(season_val, int):
                    parts.append(f"S{season_val:02d}")
                else:
                    parts.append(f"S{season_val}")

            if episode_val is not None:
                if isinstance(episode_val, int):
                    parts.append(f"E{episode_val:02d}")
                else:
                    parts.append(f"E{episode_val}")

            if parts:
                return " " + "".join(parts)
        return ""


    def _cache_initial_offline_info(self, raw_title, filepath, media_type_guess, guessit_info):
        """Caches basic info when detected offline before full Simkl ID."""
        offline_cache_key = os.path.basename(filepath).lower()
        
        year_for_cache = None
        if guessit_info and isinstance(guessit_info, dict) and 'year' in guessit_info:
            year_for_cache = guessit_info.get('year')
        elif raw_title:
            year_match = re.search(r'\b(19\d{2}|20\d{2})\b', raw_title)
            if year_match:
                try:
                    year_for_cache = int(year_match.group(1))
                except ValueError:
                    pass # Keep year_for_cache as None

        initial_offline_cache_data = {
            "title": raw_title,
            "year": year_for_cache,
            "filepath": filepath,
            "type": media_type_guess, # 'movie' or 'episode' from guessit
            "source": "offline_playback_detection",
        }
        if media_type_guess == 'episode' and guessit_info:
            initial_offline_cache_data["season"] = guessit_info.get('season')
            initial_offline_cache_data["episode"] = guessit_info.get('episode')
            raw_ep_title = guessit_info.get('episode_title')
            if raw_ep_title and not is_generic_episode_title(raw_ep_title):
                initial_offline_cache_data["episode_title"] = str(raw_ep_title).strip()


        existing_entry = self.media_cache.get(offline_cache_key)
        if existing_entry:
            if existing_entry.get('simkl_id') and not str(existing_entry.get('simkl_id')).startswith("temp_"):
                logger.info(f"Offline: '{raw_title}' (key: {offline_cache_key}) already has a Simkl ID. Skipping initial offline cache.")
                return
            if 'simkl_search' in str(existing_entry.get('source','')):
                logger.info(f"Offline: '{raw_title}' (key: {offline_cache_key}) has API-sourced cache. Skipping initial offline cache.")
                return
        
        self.media_cache.set(offline_cache_key, initial_offline_cache_data)
        logger.info(f"Offline: Cached basic info for '{raw_title}'. Key: {offline_cache_key}. Data: {initial_offline_cache_data}")
        self._send_notification(
            f"Offline {media_type_guess.capitalize()} Detected",
            f"Cached basic info for: '{raw_title}'",
            offline_only=True
        )

    def _apply_cached_info_to_state(self, cached_info):
        """Applies detailed info from cache to the current scrobbler state."""
        self.simkl_id = cached_info.get('simkl_id')
        self.movie_name = cached_info.get('movie_name', self.currently_tracking) # Official title
        self.media_type = cached_info.get('type') # Simkl type: 'movie', 'show', 'anime'
        self.season = cached_info.get('season')
        self.episode = cached_info.get('episode')
        if 'season_display' in cached_info:
            self.display_season = cached_info.get('season_display')
        if 'episode_display' in cached_info:
            self.display_episode = cached_info.get('episode_display')
        if cached_info.get('episode_title'):
            cached_ep_title = str(cached_info['episode_title']).strip()
            if not is_generic_episode_title(cached_ep_title):
                self.episode_title = cached_ep_title
            elif getattr(self, "_local_episode_title", None):
                self.episode_title = self._local_episode_title
            else:
                self.episode_title = None
        elif getattr(self, "_local_episode_title", None):
            self.episode_title = self._local_episode_title

        self._derive_display_season_episode()
        
        raw_poster = cached_info.get("poster_url") or cached_info.get("poster")
        if raw_poster:
            if raw_poster.startswith("http://") or raw_poster.startswith("https://"):
                self.poster_url = raw_poster
            else:
                self.poster_url = f"https://simkl.net/posters/{raw_poster}_m.jpg"
        if cached_info.get("year"):
            try:
                self.year = int(cached_info.get("year"))
            except (ValueError, TypeError):
                pass

        if 'duration_seconds' in cached_info and self.total_duration_seconds is None:
            self.total_duration_seconds = cached_info['duration_seconds']
            self.estimated_duration = self.total_duration_seconds
            logger.info(f"Set duration from cache for '{self.movie_name or self.currently_tracking}' from {self.total_duration_seconds}s")
        
        # Send notification for cached identification if actively tracking this item
        if self.currently_tracking and self.movie_name and self.simkl_id:
            display_text = f"Playing: '{self.movie_name}'"
            if self.media_type in ['show', 'anime']:
                suffix = self._build_episode_display_suffix()
                if suffix:
                    display_text += suffix
            elif self.media_type == 'movie' and cached_info.get('year'):
                display_text += f" ({cached_info.get('year')})"
            
            media_label = (self.media_type or 'media').capitalize()
            self._send_notification(
                f"{media_label} Identified (Cache)",
                display_text,
                online_only=True # Notifications for confirmed IDs are online-only
            )

    def _start_new_movie(self, movie_title):
        """Deprecated. Use _start_new_media_item instead."""
        # This method is essentially replaced by the richer _start_new_media_item.
        # Kept for a moment to ensure no direct calls were missed, but should be removed.
        logger.warning("_start_new_movie is deprecated. Called with: " + movie_title)
        # For safety, redirect to the new method with some defaults if called.
        self._start_new_media_item(movie_title, None, 'movie')
    def _update_tracking(self, window_info=None):
        """Update tracking for the current media, including position, duration, and state."""
        if not self.currently_tracking or not self.last_update_time:
            return None

        current_time = time.time()
        elapsed_since_last_update = current_time - self.last_update_time
        if elapsed_since_last_update < 0: elapsed_since_last_update = 0 # Clock drift?
        
        # Update filepath if it changed
        process_name = window_info.get('process_name') if window_info else None
        if process_name:
            try:
                current_player_filepath = self.get_current_filepath(process_name)
                if current_player_filepath and self.current_filepath != current_player_filepath:
                    logger.info(f"Filepath changed from '{self.current_filepath}' to '{current_player_filepath}'")
                    # This might indicate a new media item, but process_window handles new item detection.
                    # Here, we just update it if it's for the *same* tracked raw_title.
                    self.current_filepath = current_player_filepath
            except Exception as e:
                 logger.error(f"Error getting filepath during update: {e}", exc_info=False)

        # Get position and duration from player
        pos, dur = None, None
        position_updated_from_player = False
        if process_name:
            pos, dur = self.get_player_position_duration(process_name)
        if pos is not None and dur is not None and dur > 0:
            if self.total_duration_seconds is None or abs(self.total_duration_seconds - dur) > 2:
                logger.info(f"Updating total duration for '{self.movie_name or self.currently_tracking}' from {self.total_duration_seconds}s to {dur}s via player.")
                self.total_duration_seconds = dur
                self.estimated_duration = dur
            # Detect seeks
            if self.current_position_seconds is not None:
                expected_pos_increase = elapsed_since_last_update if self.state == PLAYING else 0.0
                actual_pos_increase = pos - self.current_position_seconds
                seek_threshold = 2.0
                min_seek_display = 0.5
                # Only log seek if significant and not a tiny/zero change
                if abs(actual_pos_increase - expected_pos_increase) > seek_threshold and abs(actual_pos_increase) > min_seek_display and elapsed_since_last_update > 0.1:
                    logger.info(f"Seek detected for '{self.movie_name or self.currently_tracking}': Position changed by {actual_pos_increase:.1f}s in {elapsed_since_last_update:.1f}s (Expected ~{expected_pos_increase:.1f}s).")
                    self._log_playback_event("seek", {"previous_position_seconds": round(self.current_position_seconds, 2), "new_position_seconds": pos})
                    self._notify_seek()
            self.current_position_seconds = pos
            position_updated_from_player = True
        
        # Determine current playback state (PLAYING, PAUSED, or None if unknown)
        detected_state = self._detect_playback_state(window_info)

        if detected_state is None:
            logger.debug(
                f"Playback state for '{self.movie_name or self.currently_tracking}' is unknown; "
                "skipping watch-time accumulation for this interval."
            )
            self._last_state_confirmed = False
            state_changed = False
        else:
            # Accumulate watch time only during confirmed playback
            if self._last_state_confirmed and self.state == PLAYING and detected_state == PLAYING:
                # Cap elapsed time to avoid huge jumps if app was suspended
                # Useful if position_updated_from_player is False, otherwise current_position_seconds is more reliable
                safe_elapsed = min(elapsed_since_last_update, 30.0) # Max 30s jump for accumulated time
                self.watch_time += safe_elapsed

            # Handle state changes
            state_changed = (detected_state != self.state)
            if state_changed:
                logger.info(f"Playback state for '{self.movie_name or self.currently_tracking}' changed: {self.state} -> {detected_state}")
                self.previous_state = self.state
                self.state = detected_state
                self._log_playback_event("state_change", {"previous_state": self.previous_state})

            self._last_state_confirmed = True

        self.last_update_time = current_time        # Attempt identification if Simkl ID is still missing
        if not self.simkl_id and self.currently_tracking:
            cache_key_for_lookup = os.path.basename(self.current_filepath).lower() if self.current_filepath else self.currently_tracking.lower()
            cached_info = self._get_valid_cached_info(cache_key_for_lookup, filepath=self.current_filepath, raw_title=self.currently_tracking)
            if cached_info:
                logger.info(f"Found cached Simkl info for '{self.currently_tracking}' during update: ID {cached_info['simkl_id']}")
                self._apply_cached_info_to_state(cached_info) # This updates self.simkl_id, self.movie_name etc.
            elif is_internet_connected():
                if self.media_type == 'episode' and self.current_filepath: # media_type is initial guessit type
                    self._identify_media_from_filepath(self.current_filepath)
                elif self.media_type == 'movie': # media_type is initial guessit type
                    self._identify_movie(self.currently_tracking) # Use raw title for movie search
                # If guessit type was neither, or identification failed, it remains unknown for now.
            # If identification was successful, self.simkl_id etc. are now set.

        # Log progress periodically or on significant changes
        # Use self.last_scrobble_time to track when the last "scrobble_update" event was logged
        if state_changed or position_updated_from_player or (current_time - self.last_scrobble_time > DEFAULT_POLL_INTERVAL):
            self._log_playback_event("progress_update") # Generic progress event
            # self.last_scrobble_time = current_time # Update this only when returning scrobble data below        # Check completion threshold
        if not self.completed and (current_time - self.last_progress_check > 5): # Check every 5s
            self._check_completion_threshold(use_position=position_updated_from_player)
            self.last_progress_check = current_time

        # Attempt reverse playback resume before syncing scrobble state
        if process_name:
            self._try_resume_playback(process_name, self.current_position_seconds, self.total_duration_seconds)

        # Synchronize realtime scrobble state (start / pause) with Simkl
        if detected_state is not None:
            self._sync_scrobble_state()

        # Synchronize Discord Rich Presence
        self._sync_discord_presence()

        # Determine if a scrobble update should be returned (e.g., for UI)
        # This is different from just logging progress_update.
        should_return_scrobble_data = state_changed or (current_time - self.last_scrobble_time > DEFAULT_POLL_INTERVAL)
        if should_return_scrobble_data:
            self.last_scrobble_time = current_time # Update time of last returned scrobble data
            # self._log_playback_event("scrobble_update_returned") # Optional: Differentiate logged progress from returned data
            return {
                "raw_title": self.currently_tracking,
                "movie_name": self.movie_name, # Official Simkl title
                "simkl_id": self.simkl_id,
                "media_type": self.media_type, # Simkl media type
                "season": self.season,
                "episode": self.episode,
                "state": self.state,
                "progress": self._calculate_percentage(use_position=position_updated_from_player),
                "watched_seconds": round(self.watch_time, 2),
                "current_position_seconds": self.current_position_seconds,
                "total_duration_seconds": self.total_duration_seconds,
                "estimated_duration_seconds": self.estimated_duration
            }
        return None


    def _calculate_percentage(self, use_position=False, use_accumulated=False):
        """Calculates completion percentage. Prefers position/duration if use_position is True and data is valid."""
        percentage = None
        # Prioritize position-based calculation if requested and valid data exists
        if use_position and self.current_position_seconds is not None and \
           self.total_duration_seconds is not None and self.total_duration_seconds > 0:
            percentage = min(100, (self.current_position_seconds / self.total_duration_seconds) * 100)
        # Fallback to accumulated watch time if position-based is not used or not possible,
        # or if use_accumulated is explicitly True (though use_position usually takes precedence)
        elif (use_accumulated or not use_position) and \
             self.total_duration_seconds is not None and self.total_duration_seconds > 0:
            percentage = min(100, (self.watch_time / self.total_duration_seconds) * 100)
        
        return round(percentage, 2) if percentage is not None else None


    def _build_scrobble_item(self) -> dict | None:
        """
        Builds the item payload for the Simkl Scrobble API.
        Returns None for unidentified media or temporary IDs.
        """
        if not self.simkl_id or str(self.simkl_id).startswith("temp_"):
            return None
        try:
            item_id = int(self.simkl_id)
        except (ValueError, TypeError):
            return None

        if self.media_type == "movie":
            return {"movie": {"ids": {"simkl": item_id}}}
        elif self.media_type == "show":
            if self.season is not None and self.episode is not None:
                return {
                    "show": {"ids": {"simkl": item_id}},
                    "episode": {"season": int(self.season), "number": int(self.episode)}
                }
            return None
        elif self.media_type == "anime":
            if self.episode is not None:
                ep = {"number": int(self.episode)}
                if self.season is not None:
                    ep["season"] = int(self.season)
                return {
                    "anime": {"ids": {"simkl": item_id}},
                    "episode": ep
                }
            return None
        return None

    def _current_progress_pct(self) -> float | None:
        """Calculate current playback progress percentage."""
        return self._calculate_percentage(use_position=True)

    def _scrobble_min_progress(self) -> int | None:
        """Completion threshold expressed as Simkl's min_progress URL value (50-100)."""
        return normalize_scrobble_min_progress(self.completion_threshold)

    def _is_at_or_past_threshold(self, progress: float | None) -> bool:
        """True if progress reaches the local completion threshold or Simkl's min_progress."""
        if progress is None:
            return False
        limits = [float(v) for v in (self.completion_threshold, self._scrobble_min_progress()) if v is not None]
        return float(progress) >= min(limits or [float(DEFAULT_THRESHOLD)])

    def _report_scrobble(self, action: str, progress: float) -> bool:
        """
        Reports playback state (start, pause, stop) to Simkl Scrobble API.
        """
        if not self.client_id or not self.access_token:
            return False

        item = self._build_scrobble_item()
        if not item:
            return False

        display_title = self.movie_name or self.currently_tracking
        self._last_scrobble_attempt = time.time()
        try:
            res = scrobble(action, item, progress, self.client_id, self.access_token,
                           min_progress=self._scrobble_min_progress())
        except Exception as e:
            logger.warning(f"Exception during Simkl scrobble '{action}' for '{display_title}': {e}")
            self._scrobble_retry_after = time.time() + self.SCROBBLE_RETRY_INTERVAL
            return False

        if not res.get("ok"):
            self._scrobble_retry_after = time.time() + self.SCROBBLE_RETRY_INTERVAL
            logger.warning(
                f"Simkl scrobble '{action}' for '{display_title}' not accepted "
                f"(HTTP {res.get('status')}): {res.get('error')}"
            )
            return False

        self._scrobble_retry_after = 0.0
        server_action = res.get("server_action")
        if res.get("already_completed"):
            outcome = "session already completed on Simkl"
        elif server_action == "scrobble":
            outcome = "marked watched by Simkl"
        elif server_action == "pause":
            outcome = "progress saved by Simkl"
        elif server_action == "start":
            outcome = "shown in Watching now"
        else:
            outcome = f"server action '{server_action}'"
        logger.info(
            f"Simkl scrobble '{action}' accepted for '{display_title}' at {progress:.1f}% "
            f"(HTTP {res.get('status')}, {outcome})."
        )
        expected_actions = {"start": ("start",), "pause": ("pause",), "stop": ("scrobble", "pause")}
        if server_action and server_action not in expected_actions.get(action, ()):
            logger.warning(f"Simkl answered scrobble '{action}' for '{display_title}' with unexpected action '{server_action}'.")
        return True

    def _notify_seek(self) -> None:
        """
        Records that a seek happened. Simkl's scrobble API expects no call for seeks;
        the next real play/pause/stop event carries the new progress.
        """
        self._pending_scrobble_seek = True

    def _check_completion_threshold(self, use_position: bool = True) -> bool:
        """
        Checks whether playback completion threshold has been met.
        Enforces minimum watch time to avoid false triggers
        when opening a finished file via player resume/history or skipping to the end.
        """
        if self.completed:
            return False

        completion_pct = self._calculate_percentage(use_position=use_position)
        threshold = self.completion_threshold
        if completion_pct is not None and threshold is not None and float(completion_pct) >= float(threshold):
            display_title = self.movie_name or self.currently_tracking
            configured_min_time = get_setting("min_rewatch_watch_seconds", DEFAULT_MIN_REWATCH_WATCH_SECONDS)
            min_watch_time = configured_min_time
            if self.total_duration_seconds and self.total_duration_seconds > 0:
                duration_threshold_time = self.total_duration_seconds * (float(threshold) / 100.0)
                min_watch_time = min(configured_min_time, duration_threshold_time)

            if self.watch_time < min_watch_time:
                logger.debug(
                    f"Completion threshold ({threshold}%) met for '{display_title}' at {completion_pct:.2f}%, "
                    f"but history sync deferred: watch time ({self.watch_time:.1f}s) < required threshold ({min_watch_time:.1f}s)."
                )
                return False

            logger.info(f"Completion threshold ({self.completion_threshold}%) met for '{display_title}' at {completion_pct:.2f}%.")
            self._log_playback_event("completion_threshold_reached")
            return bool(self._attempt_add_to_history())
        return False

    def _sync_scrobble_state(self) -> None:
        """
        Synchronizes playback state (start / pause) with Simkl Scrobble API.
        Only real play/pause transitions are reported, never seeks or timers.
        Respects enable_realtime_scrobble setting, min debounce and failure retry intervals.
        """
        if not get_setting("enable_realtime_scrobble", True):
            return
        if not self.currently_tracking or not self.simkl_id:
            return
        if str(self.simkl_id).startswith("temp_"):
            return
        if self.completed and self._scrobble_reported_state is None:
            return

        desired = "pause" if self.state == PAUSED else "start"
        if desired == self._scrobble_reported_state:
            return

        current_time = time.time()
        if current_time - self._last_scrobble_attempt < self.SCROBBLE_MIN_INTERVAL:
            return
        if current_time < self._scrobble_retry_after:
            return

        pct = self._current_progress_pct()
        progress_val = float(pct) if pct is not None else 0.0

        if desired == "start" and not self.completed and self._is_at_or_past_threshold(progress_val):
            # A later /scrobble/start (for any item) auto-finishes an open session that reached
            # min_progress, marking this item watched without the local watch-time check.
            # Don't open a session past the threshold until local completion accepts the watch.
            return

        ok = self._report_scrobble(desired, progress_val)
        if ok:
            self._scrobble_reported_state = desired
            self._last_reported_progress = progress_val
            self._pending_scrobble_seek = False

    def _sync_discord_presence(self, force: bool = False) -> None:
        """
        Synchronizes media playback state to Discord Rich Presence.
        """
        if not hasattr(self, "discord_rpc") or self.discord_rpc is None:
            return

        if not get_setting("enable_discord_rpc", True):
            if self._discord_reported_state != "cleared":
                self.discord_rpc.clear_presence()
                self._discord_reported_state = "cleared"
            return

        title = self.movie_name or self.currently_tracking
        if self.state == STOPPED or not title:
            if self._discord_reported_state != "cleared":
                self.discord_rpc.clear_presence()
                self._discord_reported_state = "cleared"
            return

        # Resolve poster URL, year, and episode title from state or media_cache
        poster_url = getattr(self, "poster_url", None)
        if poster_url and isinstance(poster_url, str):
            poster_url = poster_url.strip()
            if poster_url and not poster_url.startswith("http://") and not poster_url.startswith("https://"):
                poster_url = f"https://simkl.net/posters/{poster_url}_m.jpg"
                self.poster_url = poster_url

        year = getattr(self, "year", None)
        episode_title = getattr(self, "episode_title", None)
        if is_generic_episode_title(episode_title):
            episode_title = getattr(self, "_local_episode_title", None)

        if (not poster_url or not year or not episode_title) and hasattr(self, "media_cache") and self.media_cache:
            cached_item = None
            if self.simkl_id:
                _, cached_item = self.media_cache.get_by_simkl_id(self.simkl_id)
            if not cached_item and self.current_filepath:
                cached_item = self.media_cache.get(os.path.basename(self.current_filepath))
            if not cached_item and self.currently_tracking:
                cached_item = self.media_cache.get(self.currently_tracking)
            if not cached_item and self.movie_name:
                cached_item = self.media_cache.get(self.movie_name)
            if not cached_item and hasattr(self.media_cache, "cache"):
                for key in [self.movie_name, self.currently_tracking, self.current_filepath]:
                    if key and key in self.media_cache.cache:
                        cached_item = self.media_cache.cache[key]
                        break

            if cached_item:
                if not poster_url:
                    raw_poster = cached_item.get("poster_url") or cached_item.get("poster")
                    if raw_poster:
                        if raw_poster.startswith("http://") or raw_poster.startswith("https://"):
                            poster_url = raw_poster
                        else:
                            poster_url = f"https://simkl.net/posters/{raw_poster}_m.jpg"
                        self.poster_url = poster_url
                if not year:
                    raw_year = cached_item.get("year")
                    if raw_year:
                        try:
                            year = int(raw_year)
                            self.year = year
                        except (ValueError, TypeError):
                            pass
                if not episode_title and cached_item.get("episode_title"):
                    cached_ep_title = str(cached_item["episode_title"]).strip()
                    if not is_generic_episode_title(cached_ep_title):
                        episode_title = cached_ep_title
                        self.episode_title = episode_title
                    elif getattr(self, "_local_episode_title", None):
                        episode_title = self._local_episode_title
                        self.episode_title = episode_title

        final_discord_ep_title = episode_title or getattr(self, "episode_title", None)
        if is_generic_episode_title(final_discord_ep_title):
            final_discord_ep_title = getattr(self, "_local_episode_title", None)
        if is_generic_episode_title(final_discord_ep_title):
            final_discord_ep_title = None

        is_paused = (self.state == PAUSED)
        self.discord_rpc.update_presence(
            title=title,
            year=year if self.movie_name else None,
            media_type=self.media_type or "movie",
            season=self.display_season or self.season,
            episode=self.display_episode or self.episode,
            episode_title=final_discord_ep_title,
            current_position=self.current_position_seconds,
            total_duration=self.total_duration_seconds or self.estimated_duration,
            poster_url=poster_url,
            simkl_id=self.simkl_id,
            is_paused=is_paused,
            force=force
        )
        self._discord_reported_state = "paused" if is_paused else "playing"

    # Backward-compatible alias
    _update_discord_rpc = _sync_discord_presence

    def _detect_playback_state(self, window_info):
        """
        Detect current playback state (PLAYING, PAUSED, or None if unknown).

        When a player integration provides `is_paused()`, a missing or unreadable
        status returns None (unless the window title explicitly indicates pause)
        so callers skip watch-time accumulation rather than assuming playback.
        """
        has_pause_api = False
        if window_info:
            process_name = window_info.get('process_name')
            if process_name:
                try:
                    integration = self._get_player_integration(process_name.lower())
                    if integration and hasattr(integration, "is_paused"):
                        has_pause_api = True
                        if integration.__class__.__name__ == "MPVWrapperIntegration":
                            paused = integration.is_paused(process_name)
                        else:
                            paused = integration.is_paused()
                        if paused is not None:
                            return PAUSED if bool(paused) else PLAYING
                except Exception as e:
                    logger.debug(f"Error checking is_paused on player integration: {e}")

            if window_info.get('title'):
                title_lower = window_info['title'].lower()
                pause_keywords = ["paused", "- pause", "[paused]"]
                if any(keyword in title_lower for keyword in pause_keywords):
                    return PAUSED

        if has_pause_api:
            return None
        return PLAYING

    def _detect_pause(self, window_info):
        """Detect if playback is paused based on player status or window title keywords."""
        return self._detect_playback_state(window_info) == PAUSED

    @staticmethod
    def _format_timestamp(seconds: float) -> str:
        """Format seconds into M:SS or H:MM:SS."""
        total_seconds = int(round(seconds))
        hours = total_seconds // 3600
        minutes = (total_seconds % 3600) // 60
        secs = total_seconds % 60
        if hours > 0:
            return f"{hours}:{minutes:02d}:{secs:02d}"
        else:
            return f"{minutes}:{secs:02d}"

    def _find_matching_playback(self, sessions: list[dict]) -> dict | None:
        """
        Finds the matching playback session from Simkl for the currently tracked media.
        Returns the session with the most recent paused_at timestamp.
        """
        if not sessions or not isinstance(sessions, list):
            return None
        if not self.simkl_id or str(self.simkl_id).startswith("temp_"):
            return None
        try:
            target_id = int(self.simkl_id)
        except (ValueError, TypeError):
            return None

        candidates = []
        for session in sessions:
            if not isinstance(session, dict):
                continue
            if self.media_type == "movie":
                movie = session.get("movie") or (session if session.get("type") == "movie" else None)
                if isinstance(movie, dict):
                    ids = movie.get("ids", {})
                    simkl_id = ids.get("simkl") or ids.get("simkl_id")
                    if simkl_id is not None and int(simkl_id) == target_id:
                        candidates.append(session)
            elif self.media_type in ("show", "anime"):
                media_obj = session.get("show") or session.get("anime")
                ep = session.get("episode")
                if isinstance(media_obj, dict) and isinstance(ep, dict):
                    ids = media_obj.get("ids", {})
                    simkl_id = ids.get("simkl") or ids.get("simkl_id")
                    if simkl_id is not None and int(simkl_id) == target_id:
                        ep_number = ep.get("number")
                        if ep_number is not None and self.episode is not None and int(ep_number) == int(self.episode):
                            if self.season is not None and ep.get("season") is not None:
                                if int(ep.get("season")) != int(self.season):
                                    continue
                            candidates.append(session)

        if not candidates:
            return None

        candidates.sort(key=lambda s: str(s.get("paused_at", "")), reverse=True)
        return candidates[0]

    def _try_resume_playback(self, process_name: str, position: float | None, duration: float | None) -> None:
        """
        Attempts to resume playback from Simkl's saved progress position.
        Runs at most once per tracked media item.
        """
        if self._resume_done:
            return

        if not get_setting("enable_playback_resume", True):
            self._resume_done = True
            return

        if not self.client_id or not self.access_token:
            self._resume_done = True
            return

        if not self.simkl_id or str(self.simkl_id).startswith("temp_"):
            return

        if duration is None or duration <= 0:
            return

        if self._resume_sessions is None:
            media_type_filter = "movies" if self.media_type == "movie" else "episodes"
            try:
                sessions = get_playback_sessions(self.client_id, self.access_token, media_type=media_type_filter)
            except Exception as e:
                logger.warning(f"Error fetching playback sessions from Simkl: {e}")
                sessions = None

            if sessions is None:
                self._resume_done = True
                return
            self._resume_sessions = sessions

        matching = self._find_matching_playback(self._resume_sessions)
        self._resume_done = True
        if not matching:
            return

        progress = float(matching.get("progress", 0.0))
        threshold = float(self.completion_threshold) if self.completion_threshold is not None else 80.0
        if not (self.MIN_RESUME_PROGRESS <= progress < threshold):
            return

        tolerance = float(get_setting("resume_start_tolerance_seconds", 30))
        current_pos = float(position) if position is not None else 0.0
        if current_pos > tolerance:
            logger.info(f"Playback resume skipped for '{self.movie_name or self.currently_tracking}': current position {current_pos:.1f}s exceeds tolerance {tolerance:.1f}s.")
            return

        target = (progress / 100.0) * float(duration)
        if abs(current_pos - target) <= 5.0:
            logger.info(f"Playback resume skipped: position {current_pos:.1f}s already close to target {target:.1f}s.")
            return

        integration = self._get_player_integration(process_name.lower()) if process_name else None
        if not integration or not hasattr(integration, "seek_absolute"):
            return

        if integration.__class__.__name__ == "MPVWrapperIntegration":
            seek_ok = integration.seek_absolute(target, process_name)
        else:
            seek_ok = integration.seek_absolute(target)

        if seek_ok:
            self.current_position_seconds = target
            osd_text = f"[Simkl] Resumed at {int(round(progress))}% ({self._format_timestamp(target)})"
            if hasattr(integration, "show_osd"):
                if integration.__class__.__name__ == "MPVWrapperIntegration":
                    integration.show_osd(osd_text, 3500, process_name)
                else:
                    integration.show_osd(osd_text, 3500)

            logger.info(f"Simkl playback resumed for '{self.movie_name or self.currently_tracking}' at {progress:.1f}% ({self._format_timestamp(target)}).")
            self._log_playback_event("resume_applied", extra_data={
                "playback_id": matching.get("id"),
                "resumed_progress": progress,
                "target_seconds": round(target, 2),
                "previous_position_seconds": round(current_pos, 2)
            })

    def _clear_saved_playback(self, force_refresh: bool = False) -> None:
        """
        Removes any saved/paused playback session for the completed item from Simkl.
        Only acts if a pause was reported or a resume was applied during tracking,
        unless force_refresh=True (e.g. when stopped near 0% to clear active session).
        Swallows all errors so completion is never interrupted.
        """
        if not force_refresh and self._scrobble_reported_state != "pause" and self._resume_sessions is None:
            return

        if not self.client_id or not self.access_token:
            return

        if not self.simkl_id or str(self.simkl_id).startswith("temp_"):
            return

        try:
            sessions = None if force_refresh else self._resume_sessions
            if sessions is None:
                media_type_filter = "movies" if self.media_type == "movie" else "episodes"
                sessions = get_playback_sessions(self.client_id, self.access_token, media_type=media_type_filter)

            if not sessions:
                return

            matching = self._find_matching_playback(sessions)
            if matching and matching.get("id"):
                playback_id = matching["id"]
                deleted = delete_playback(playback_id, self.client_id, self.access_token)
                if deleted:
                    logger.info(f"Deleted Simkl playback session {playback_id} for completed item '{self.movie_name or self.currently_tracking}'.")
        except Exception as e:
            logger.debug(f"Failed to clear saved playback from Simkl: {e}")

    def end_scrobble_session_for_reidentification(self):
        """
        Close the Simkl session opened for the current identity before it is replaced.

        Tray retry swaps simkl_id mid-playback. Left open, the old item stays "watching
        now", the new item never gets its own /scrobble/start (the reported state already
        matches), and a later /scrobble/start auto-finishes the old session if it reached
        min_progress, marking the wrong item watched.
        """
        had_session = self._scrobble_reported_state is not None
        if had_session and get_setting("enable_realtime_scrobble", True):
            display_title = self.movie_name or self.currently_tracking
            try:
                # Below min_progress a stop resolves to a pause; that saved playback is deleted below.
                self._report_scrobble("stop", 0.0)
            except Exception as e:
                logger.warning(f"Error closing scrobble session before re-identifying '{display_title}': {e}")
            self._clear_saved_playback(force_refresh=True)

        self._scrobble_reported_state = None
        self._pending_scrobble_seek = False
        self._last_reported_progress = None
        self._resume_sessions = None
        return had_session

    def stop_tracking(self):
        """Stop tracking the current media item and reset state."""
        if not self.currently_tracking:
            self.episode_title = None
            self._local_episode_title = None
            if hasattr(self, "discord_rpc") and self.discord_rpc:
                try:
                    self.discord_rpc.clear_presence()
                except Exception as e:
                    logger.debug(f"Error clearing Discord presence on stop: {e}")
                self._discord_reported_state = "cleared"
            return None

        final_raw_title = self.currently_tracking
        final_movie_name = self.movie_name
        final_simkl_id = self.simkl_id
        final_media_type = self.media_type
        final_season = self.season
        final_episode = self.episode
        final_state_on_stop = self.state # State just before stopping
        final_pos = self.current_position_seconds
        final_watch_time = self.watch_time
        final_total_duration = self.total_duration_seconds
        final_estimated_duration = self.estimated_duration
        
        # Check completion one last time before stopping
        # Use a stricter check if it wasn't already marked complete by _update_tracking
        if not self.completed:
            self._check_completion_threshold(use_position=True)

        final_completion_pct = self._calculate_percentage(use_position=True) # Prefer position at stop
        has_reported_scrobble = (self._scrobble_reported_state is not None)

        if get_setting("enable_realtime_scrobble", True):
            display_title = final_movie_name or final_raw_title
            if self.completed:
                # Local completion (threshold, minimum watch time, rewatch rules) already accepted
                # this watch, so closing with stop is safe. Drop any residual paused playback.
                if has_reported_scrobble:
                    try:
                        pct = float(final_completion_pct) if final_completion_pct is not None else 100.0
                        self._report_scrobble("stop", pct)
                    except Exception as e:
                        logger.warning(f"Error stopping scrobble on close for '{display_title}': {e}")
                self._clear_saved_playback(force_refresh=True)
            else:
                pct = float(final_completion_pct) if final_completion_pct is not None else None
                should_save_progress = (
                    pct is not None
                    and pct >= self.MIN_RESUME_PROGRESS
                    and (has_reported_scrobble or self.watch_time >= self.MIN_REPORT_WATCH_SECONDS)
                )
                if should_save_progress:
                    # Never stop an unaccepted watch: stop >= min_progress marks it watched on Simkl,
                    # bypassing the local minimum watch time (e.g. seeking to the end to preview).
                    # pause saves the position and closes the open session without marking watched.
                    if self._is_at_or_past_threshold(pct):
                        logger.info(
                            f"'{display_title}' stopped at {pct:.1f}% before the minimum watch time was met; "
                            f"saving progress on Simkl instead of marking watched."
                        )
                    try:
                        self._report_scrobble("pause", pct)
                    except Exception as e:
                        logger.warning(f"Error saving progress on stop for '{display_title}': {e}")
                elif has_reported_scrobble:
                    # Stopped near the start (or duration unknown): end the "Watching now" session
                    # and delete the near-zero playback the stop leaves behind.
                    stop_pct = pct if pct is not None and not self._is_at_or_past_threshold(pct) else 0.0
                    try:
                        self._report_scrobble("stop", stop_pct)
                    except Exception as e:
                        logger.warning(f"Error stopping scrobble on close for '{display_title}': {e}")
                    self._clear_saved_playback(force_refresh=True)
        elif self.completed:
            self._clear_saved_playback(force_refresh=True)

        log_message = f"Tracking stopped for '{final_movie_name or final_raw_title}'"
        if self.completed:
            log_message += " (marked as completed/synced)."
        logger.info(log_message)

        self._log_playback_event("stop_tracking", extra_data={
            "final_state_before_stop": final_state_on_stop,
            "final_position_seconds": final_pos,
            "final_watch_time_seconds": round(final_watch_time, 2)
        })

        if hasattr(self, "discord_rpc") and self.discord_rpc:
            try:
                self.discord_rpc.clear_presence()
                self._discord_reported_state = "cleared"
            except Exception as e:
                logger.warning(f"Error clearing Discord presence on stop: {e}")

        # Reset all tracking variables
        self.currently_tracking = None
        self.start_time = None
        self.last_update_time = None
        self.watch_time = 0
        self.state = STOPPED
        self.previous_state = STOPPED
        self._last_state_confirmed = True
        self.estimated_duration = None
        self.simkl_id = None
        self.movie_name = None
        self.completed = False # Reset completion for the next item
        self.current_position_seconds = 0
        self.total_duration_seconds = None
        self.current_filepath = None
        self.media_type = None
        self.season = None
        self.episode = None
        self.poster_url = None
        self.year = None
        self.episode_title = None
        self._local_episode_title = None
        self._scrobble_reported_state = None
        self._last_scrobble_attempt = 0.0
        self._scrobble_retry_after = 0.0
        self._pending_scrobble_seek = False
        self._last_reported_progress = None
        self._resume_done = False
        self._resume_sessions = None
        # self.last_backlog_attempt_time should persist for items, not cleared globally here.        
        return {
            "raw_title": final_raw_title,
            "movie_name": final_movie_name,
            "simkl_id": final_simkl_id,
            "media_type": final_media_type,
            "season": final_season,
            "episode": final_episode,
            "state": STOPPED,
            "progress": self._calculate_percentage(use_position=True) or self._calculate_percentage(use_accumulated=True), # Recalculate with final values
            "watched_seconds": round(final_watch_time, 2),
            "current_position_seconds": final_pos,
            "total_duration_seconds": final_total_duration,
            "estimated_duration_seconds": final_estimated_duration
        }

    def _find_cached_episode(self, show_title, season, episode):
        """
        Find a cached episode entry for the same show+season+episode combination.
        Returns the cached info if found, None otherwise.
        """
        all_cached_entries = self.media_cache.get_all()
        show_title_lower = show_title.lower()
        
        for cache_key, cache_data in all_cached_entries.items():
            if not isinstance(cache_data, dict):
                continue
                
            # Check if this entry matches our show+season+episode
            cached_title = cache_data.get('movie_name', '')
            cached_season = cache_data.get('season')
            cached_episode = cache_data.get('episode')
            cached_simkl_id = cache_data.get('simkl_id')
            
            # Must have a valid Simkl ID and match show+season+episode
            if (cached_simkl_id and 
                not str(cached_simkl_id).startswith("temp_") and
                cached_season == season and 
                cached_episode == episode and
                cached_title.lower() == show_title_lower):
                return cache_data
                
        return None    
    def _identify_media_from_filepath(self, filepath, guessit_info=None, retry_attempt=1):
        """
        Identifies media (movie or episode) using Simkl /search/file and updates state.
        Handles offline fallback using guessit with retry mechanism.
        """
        max_retries = 3
        
        if not self.client_id:
            logger.warning("Cannot identify media from filepath: Missing Client ID.")
            return

        if (guessit_info and guessit_info.get('type') == 'movie') or self.media_type == 'movie':
            title_for_movie_search = parse_filename_from_path(filepath) if filepath else None
            title_for_movie_search = title_for_movie_search or self.currently_tracking
            title_for_movie_search = title_for_movie_search or (guessit_info.get('title') if guessit_info else None)
            if title_for_movie_search:
                logger.info(
                    "Detected movie filepath '%s'; using Simkl movie title search for '%s' instead of /search/file.",
                    filepath,
                    title_for_movie_search,
                )
                self._identify_movie(title_for_movie_search)
            else:
                logger.warning("Cannot identify movie filepath '%s': no usable title.", filepath)
            return

        cache_key = os.path.basename(filepath).lower()
        cached_info = self._get_valid_cached_info(cache_key, filepath=filepath, guessit_info=guessit_info)

        if cached_info:
            logger.info(f"Using cached Simkl info for file '{cache_key}': ID {cached_info['simkl_id']}")
            self._apply_cached_info_to_state(cached_info)
            return

        # For episodes, check if we have cached info for the same show+season+episode combination
        # to avoid redundant API calls for the same episode with different filenames
        if guessit_info and guessit_info.get('type') == 'episode':
            show_title = guessit_info.get('title')
            season = guessit_info.get('season')
            episode = guessit_info.get('episode')
            
            if show_title and season is not None and episode is not None:
                # Check all cached entries for the same show+season+episode
                existing_episode_info = self._find_cached_episode(show_title, season, episode)
                if existing_episode_info:
                    logger.info(f"Found existing cached episode for '{show_title}' S{season}E{episode}: ID {existing_episode_info['simkl_id']}")
                    # Cache this filename pointing to the same episode info to avoid future lookups
                    self.media_cache.set(cache_key, existing_episode_info)
                    self._apply_cached_info_to_state(existing_episode_info)
                    return

        # Check for invalid guessit detection and retry if needed
        if guessit_info:
            title = guessit_info.get('title')
            year = guessit_info.get('year')
            if title == '?' or year == 0:
                if retry_attempt <= max_retries:
                    logger.warning(f"Invalid guessit detection for file '{filepath}' (attempt {retry_attempt}/{max_retries}): title='{title}', year={year}. Retrying...")
                    # Retry with fresh guessit parsing
                    try:
                        if guessit:
                            new_guessit_info = guessit.guessit(os.path.basename(filepath))
                            # Recursive call with incremented retry counter
                            return self._identify_media_from_filepath(filepath, new_guessit_info, retry_attempt + 1)
                    except Exception as e:
                        logger.error(f"Error during guessit retry: {e}")
                else:
                    logger.error(f"Failed to get valid detection after {max_retries} attempts for file '{filepath}'. Skipping.")
                    self._send_notification("Media Detection Failed", f" File skipped. Could not identify '{os.path.basename(filepath)}' after {max_retries} attempts.")
                    return

        if not is_internet_connected():
            logger.warning(f"Offline: Cannot identify '{filepath}' via Simkl API. Using guessit fallback if available.")
            self._handle_offline_identification_fallback(filepath, guessit_info, cache_key, retry_attempt)
            return

        if self._is_file_search_rate_limited(filepath):
            self._skip_rate_limited_file_search(filepath)
            return

        # Tray retry clears media_type before re-identifying, so fall back to the guessit type.
        expects_episode = self.media_type == 'episode' or (
            self.media_type is None and bool(guessit_info) and guessit_info.get('type') == 'episode'
        )

        try:
            self._record_file_search_attempt(filepath)
            logger.info(f"Querying Simkl API with file: '{filepath}' (attempt {retry_attempt}/{max_retries})")
            result = search_file(filepath, self.client_id)

            if result and expects_episode and not self._file_search_result_is_preferred(result, filepath, guessit_info):
                logger.info(
                    "Simkl /search/file returned a valid but incomplete/non-preferred result for '%s'. Trying normalized file-search variants.",
                    filepath
                )
                if self._identify_media_with_file_search_variants(filepath, guessit_info, cache_key, include_original=False):
                    return
                logger.warning(
                    "Rejecting non-preferred Simkl /search/file result for '%s' after normalized variants failed.",
                    filepath,
                )
                self.backlog_cleaner.add(
                    filepath,
                    os.path.basename(filepath),
                    additional_data={
                        "type": "episode",
                        "original_filepath": filepath,
                        "source": "non_preferred_file_search",
                    },
                )
                self._send_notification(
                    "Episode Detection Needs Review",
                    f"Skipped ambiguous Simkl result for '{os.path.basename(filepath)}'.",
                    online_only=True,
                )
                return

            if result and not self._simkl_file_result_matches_expected(result, filepath, guessit_info):
                basename = os.path.basename(filepath)
                basename_result = None
                if basename and basename != filepath:
                    logger.warning(
                        "Simkl /search/file result did not match filename parse for '%s'. Retrying with basename only.",
                        filepath
                    )
                    basename_result = search_file(basename, self.client_id)

                if basename_result and self._simkl_file_result_matches_expected(basename_result, filepath, guessit_info):
                    logger.info("Simkl basename file search produced a filename-compatible result for '%s'.", basename)
                    result = basename_result
                else:
                    logger.warning("Simkl /search/file could not produce a filename-compatible result for '%s'.", filepath)
                    if self.media_type == 'movie' and self.currently_tracking:
                        logger.info("Falling back to title search for movie '%s'.", self.currently_tracking)
                        self._identify_movie(self.currently_tracking)
                    elif expects_episode:
                        if not self._identify_media_with_file_search_variants(filepath, guessit_info, cache_key, include_original=False):
                            self.backlog_cleaner.add(
                                filepath,
                                os.path.basename(filepath),
                                additional_data={
                                    "type": "episode",
                                    "original_filepath": filepath,
                                    "source": "mismatched_file_search"
                                }
                            )
                            self._send_notification(
                                "Episode Detection Needs Review",
                                f"Skipped mismatched Simkl result for '{os.path.basename(filepath)}'.",
                                online_only=True
                            )
                    return

            # Check for invalid Simkl show detection (e.g., title='?' or year=0)
            if result:
                media_item = result.get('show') or result.get('movie')
                if media_item:
                    title = media_item.get('title', '')
                    year = media_item.get('year', 0)
                    if title == '?' or year == 0:
                        if retry_attempt <= max_retries:
                            logger.warning(f"Invalid Simkl detection for file '{filepath}' (attempt {retry_attempt}/{max_retries}): Title='{title}', Year={year}. Retrying...")
                            # Wait a moment before retry
                            time.sleep(1)
                            return self._identify_media_from_filepath(filepath, guessit_info, retry_attempt + 1)
                        else:
                            logger.error(f"Failed to get valid Simkl detection after {max_retries} attempts for file '{filepath}'. Skipping.")
                            self._send_notification("Simkl Detection Failed", f" File skipped. Could not identify '{os.path.basename(filepath)}' after {max_retries} attempts.")
                            return  # Do not track or cache invalid entries

            # Existing logic for processing valid results
            if result:
                result = self._add_filename_episode_context_to_result(result, filepath, guessit_info)
                logger.info(f"SIMKL API returned result for file search: {result}")
                self._process_simkl_search_result(result, filepath, cache_key, "simkl_search_file")
                self.clear_file_search_rate_limit(filepath)
            else:
                if not is_internet_connected():
                    logger.warning(
                        "Simkl /search/file could not run for '%s' because connectivity was lost. Keeping filename fallback until online.",
                        filepath,
                    )
                    self._handle_offline_identification_fallback(filepath, guessit_info, cache_key)
                    return

                logger.warning(f"Simkl /search/file found no match for '{filepath}'. Trying alternative with title search.")
                # If file search fails, try a type-appropriate title search fallback.
                if expects_episode and self._identify_media_with_file_search_variants(filepath, guessit_info, cache_key, include_original=False):
                    return
                elif self.currently_tracking and self.media_type == 'movie':
                    logger.info(f"Attempting title search with: '{self.currently_tracking}'")
                    self._identify_movie(self.currently_tracking)
                else:
                    logger.info(f"Simkl /search/file found no match for '{filepath}'. Storing guessit fallback if available.")
                    self._store_guessit_fallback_data(filepath, guessit_info, cache_key)

        except RequestException as e:
            logger.warning(f"Network error during Simkl file identification for '{filepath}': {e}")
            if expects_episode: # initial guessit type (or guessit hint after tray retry)
                self.backlog_cleaner.add(filepath, os.path.basename(filepath), additional_data={"type": "episode", "original_filepath": filepath, "source": "failed_file_search"})
            self._store_guessit_fallback_data(filepath, guessit_info, cache_key) # Fallback on network error
        except Exception as e:
            logger.error(f"Error during Simkl file identification for '{filepath}': {e}", exc_info=True)
            self._store_guessit_fallback_data(filepath, guessit_info, cache_key) # Fallback on other errors    
    def _handle_offline_identification_fallback(self, filepath, guessit_info, cache_key, retry_attempt=1):
        """Handles offline identification using guessit with retry mechanism."""
        max_retries = 3
        
        if not guessit:
            logger.warning("Guessit library not available for offline fallback.")
            return

        try:
            info_to_use = guessit_info
            if not info_to_use and filepath: # If no pre-parsed info, try to parse now
                info_to_use = guessit.guessit(os.path.basename(filepath))
            
            if isinstance(info_to_use, dict) and info_to_use.get('title'):
                # Check for invalid guessit detection and retry if needed
                title = info_to_use.get('title')
                year = info_to_use.get('year', 0)
                is_episode_guess = (
                    info_to_use.get('type') == 'episode'
                    and info_to_use.get('season') is not None
                    and info_to_use.get('episode') is not None
                )
                if title == '?' or (year == 0 and not is_episode_guess):
                    if retry_attempt <= max_retries:
                        logger.warning(f"Invalid offline guessit detection for file '{filepath}' (attempt {retry_attempt}/{max_retries}): title='{title}', year={year}. Retrying...")
                        # Wait a moment and retry
                        time.sleep(1)
                        try:
                            new_guessit_info = guessit.guessit(os.path.basename(filepath))
                            return self._handle_offline_identification_fallback(filepath, new_guessit_info, cache_key, retry_attempt + 1)
                        except Exception as e:
                            logger.error(f"Error during offline guessit retry: {e}")
                            return
                    else:
                        logger.error(f"Failed to get valid offline detection after {max_retries} attempts for file '{filepath}'. Skipping.")
                        self._send_throttled_notification(
                            f"offline_detection_failed_{os.path.basename(filepath)}", 
                            "Offline Media Detection Failed", 
                            f" File skipped. Could not extract title from '{os.path.basename(filepath)}' after {max_retries} attempts.", 
                            throttle_minutes=60,  # Only notify once per hour for the same file
                            offline_only=True
                        )
                        return
                
                self.media_type = info_to_use.get('type', 'episode') # Guessit 'episode' or 'movie'
                self.movie_name = info_to_use.get('title') # This becomes the stand-in for official title offline
                self.season = info_to_use.get('season')
                self.episode = info_to_use.get('episode')
                cache_year = info_to_use.get('year') or self._year_from_path_context(filepath)
                # Simkl ID remains None

                logger.info(f"Offline fallback (guessit): Title='{self.movie_name}', Type='{self.media_type}', "
                            f"S={self.season if self.season is not None else 'N/A'}, "
                            f"E={self.episode if self.episode is not None else 'N/A'}")
                
                self.media_cache.set(cache_key, {
                    "movie_name": self.movie_name, # Using movie_name for consistency
                    "type": self.media_type, # Store guessit type
                    "season": self.season,
                    "episode": self.episode,
                    "year": cache_year,
                    "source": "guessit_fallback_offline",
                    "original_filepath": filepath
                })
                
                display_text = f"Using Filename Data: '{self.movie_name}'"
                if self.media_type == 'episode' and self.season is not None and self.episode is not None:
                    display_text += f" S{self.season}E{self.episode}"
                self._send_notification("Offline Media Detection", display_text, offline_only=True)
            else:
                if retry_attempt <= max_retries:
                    logger.warning(f"Guessit couldn't extract valid title from '{filepath}' for offline fallback (attempt {retry_attempt}/{max_retries}). Retrying...")
                    # Wait a moment and retry
                    time.sleep(1)
                    try:
                        new_guessit_info = guessit.guessit(os.path.basename(filepath))
                        return self._handle_offline_identification_fallback(filepath, new_guessit_info, cache_key, retry_attempt + 1)
                    except Exception as e:
                        logger.error(f"Error during offline guessit retry: {e}")
                        return
                else:
                    logger.error(f"Guessit couldn't extract valid title from '{filepath}' for offline fallback after {max_retries} attempts. Skipping.")
                    self._send_throttled_notification(
                        f"offline_detection_failed_{os.path.basename(filepath)}", 
                        "Offline Media Detection Failed", 
                        f" File skipped. Could not extract title from '{os.path.basename(filepath)}' after {max_retries} attempts.", 
                        throttle_minutes=60,  # Only notify once per hour for the same file
                        offline_only=True
                    )
        except Exception as e:
            logger.error(f"Error using guessit for offline fallback: {e}", exc_info=True)

    def _process_simkl_search_result(self, result, original_input, cache_key, source_description):
        """Processes a search result from Simkl (either file or title search) and updates state."""
        media_item = None # This will hold the 'movie' or 'show' object
        simkl_type = None # This will be 'movie', 'show', or 'anime' from Simkl
        episode_details_from_api = {}

        if 'show' in result:
            media_item = result['show']
            simkl_type = media_item.get('type', 'show') # Could be 'anime'
            episode_details_from_api = result.get('episode', {})
        elif 'movie' in result:
            media_item = result['movie']
            simkl_type = 'movie'
        elif isinstance(result, list) and result: # Handle list results (e.g., from search_movie)
            # Assume the first result is the most relevant
            # Need to check if the first item itself contains 'movie' or is the movie object
            first_result = result[0]
            if 'movie' in first_result:
                media_item = first_result['movie']
                simkl_type = 'movie'
            elif first_result.get('type') == 'movie':
                media_item = first_result 
                simkl_type = 'movie'
            else:
                logger.warning(f"Unknown structure in first search result: {first_result}")
                return
        elif isinstance(result, dict) and result.get('type') == 'movie': # Direct movie object from search_movie
            media_item = result
            simkl_type = 'movie'
        else:
            logger.warning(f"Simkl search response missing expected 'movie' or 'show' fields: {result}")
            return

        if not (media_item and 'ids' in media_item and media_item['ids'].get('simkl')):
            logger.warning(f"Simkl search found a result but no valid Simkl ID was present. Media item: {media_item}")
            return

        self.simkl_id = media_item['ids']['simkl']
        self.movie_name = media_item.get('title', self.currently_tracking) # Official title
        self.media_type = simkl_type # Simkl's type ('movie', 'show', 'anime')

        # Episode/Season for shows/anime from /search/file result
        self.season = None
        self.episode = None
        if simkl_type in ['show', 'anime']:
            if 'season' in episode_details_from_api:
                self.season = episode_details_from_api['season']
            if 'episode' in episode_details_from_api:
                self.episode = episode_details_from_api['episode']
            ep_title = episode_details_from_api.get('title') or episode_details_from_api.get('name')
            if ep_title and not is_generic_episode_title(str(ep_title).strip()):
                self.episode_title = str(ep_title).strip()
            elif getattr(self, "_local_episode_title", None):
                self.episode_title = self._local_episode_title
            else:
                self.episode_title = None
        
        self._derive_display_season_episode()

        year = media_item.get('year')
        runtime_minutes = media_item.get('runtime') or episode_details_from_api.get('runtime')
        
        log_parts = [
            f"Simkl identified '{original_input}' as: Type='{self.media_type}'",
            f"Title='{self.movie_name}'",
            f"ID={self.simkl_id}",
            f"Year={year}" if year else "",
        ]
        if self.media_type in ['show', 'anime']:
            if self.season is not None: log_parts.append(f"Season={self.season}")
            if self.episode is not None: log_parts.append(f"Episode={self.episode}")
            if getattr(self, "episode_title", None): log_parts.append(f"EpisodeTitle='{self.episode_title}'")
        
        logger.info(", ".join(filter(None, log_parts)))

        # Prepare arguments for cache_media_info, potentially overriding with get_show_details
        # These are initialized with values from the search_file result (media_item, episode_details_from_api)
        # self.simkl_id, self.movie_name, self.media_type, self.season, self.episode, year, runtime_minutes are already set.
        
        final_simkl_id_for_cache = self.simkl_id
        final_display_name_for_cache = self.movie_name
        final_media_type_for_cache = self.media_type
        final_season_for_cache = self.season # Episode specific, from search_file
        final_episode_for_cache = self.episode # Episode specific, from search_file
        final_year_for_cache = year
        final_runtime_minutes_for_cache = runtime_minutes # Already considers episode-specific runtime from search_file
        final_api_ids_for_cache = media_item.get('ids', {})
        final_overview_for_cache = media_item.get('overview') or episode_details_from_api.get('overview')
        final_poster_url_for_cache = media_item.get('poster') or episode_details_from_api.get('poster')
        final_episode_title_for_cache = getattr(self, "episode_title", None)
        if is_generic_episode_title(final_episode_title_for_cache):
            final_episode_title_for_cache = getattr(self, "_local_episode_title", None)
        if is_generic_episode_title(final_episode_title_for_cache):
            final_episode_title_for_cache = None
        # Default _api_full_details to the media_item from search_file result
        final_api_full_details_for_cache = media_item

        if final_media_type_for_cache in ['show', 'anime'] and final_simkl_id_for_cache and self.client_id and self.access_token:
            if is_internet_connected():
                logger.info(f"Fetching full show details for '{final_display_name_for_cache}' (ID: {final_simkl_id_for_cache}) to enhance cache.")
                detailed_show_info_api = get_show_details(final_simkl_id_for_cache, self.client_id, self.access_token)
                if detailed_show_info_api:
                    logger.info(f"Successfully fetched full details for show/anime ID {final_simkl_id_for_cache}.")
                    final_api_full_details_for_cache = detailed_show_info_api # Use this richer data for cache

                    # Update arguments for cache_media_info with richer data from get_show_details
                    final_display_name_for_cache = detailed_show_info_api.get('title', final_display_name_for_cache)
                    final_media_type_for_cache = detailed_show_info_api.get('type', final_media_type_for_cache) # API's type is canonical
                    final_year_for_cache = detailed_show_info_api.get('year', final_year_for_cache)
                    
                    # Overview: Prefer show's overview if episode overview from search_file was empty or not present
                    episode_overview_from_search = episode_details_from_api.get('overview')
                    if not (episode_overview_from_search and episode_overview_from_search.strip()):
                        final_overview_for_cache = detailed_show_info_api.get('overview', final_overview_for_cache)
                    # else, keep episode_overview_from_search if it was valid
                    
                    # Poster: Prefer poster_url from get_show_details if available
                    final_poster_url_for_cache = detailed_show_info_api.get('poster_url') or \
                                                 detailed_show_info_api.get('poster') or \
                                                 final_poster_url_for_cache
                    
                    # IDs: Merge, prioritizing get_show_details (which should include anilist_id if my prev changes worked)
                    final_api_ids_for_cache = {**final_api_ids_for_cache, **detailed_show_info_api.get('ids', {})}

                    # Runtime: get_show_details provides show's typical runtime.
                    # final_runtime_minutes_for_cache already has episode-specific runtime from search_file if available.
                    # Only update if search_file didn't provide episode runtime and get_show_details provides a show runtime.
                    if not episode_details_from_api.get('runtime') and detailed_show_info_api.get('runtime'):
                        try:
                            final_runtime_minutes_for_cache = int(detailed_show_info_api.get('runtime'))
                        except (ValueError, TypeError):
                            logger.warning(f"Could not parse runtime from get_show_details: {detailed_show_info_api.get('runtime')}")
                else:
                    logger.warning(f"Failed to fetch full show details for ID {final_simkl_id_for_cache}. Using data from search/file.")
            else:
                logger.info(f"Offline: Cannot fetch full show details for ID {final_simkl_id_for_cache}. Using data from search/file.")

        original_filepath_for_cache = None
        if isinstance(original_input, str) and (os.path.sep in original_input or (os.path.altsep and os.path.altsep in original_input)):
            original_filepath_for_cache = original_input

        self.cache_media_info(
            original_title_key=cache_key,
            simkl_id=final_simkl_id_for_cache,
            display_name=final_display_name_for_cache,
            media_type=final_media_type_for_cache,
            season=final_season_for_cache, # Season/Episode are from search_file (episode context)
            episode=final_episode_for_cache, # Season/Episode are from search_file (episode context)
            year=final_year_for_cache,
            runtime_minutes=final_runtime_minutes_for_cache,
            api_ids=final_api_ids_for_cache,
            overview=final_overview_for_cache,
            poster_url=final_poster_url_for_cache,
            source_description=source_description,
            original_filepath_if_any=original_filepath_for_cache,
            season_display=self.display_season,
            episode_display=self.display_episode,
            _api_full_details=final_api_full_details_for_cache, # This now passes the richer details
            episode_title=final_episode_title_for_cache
        )
        
        # Notification logic: cache_media_info handles notifications if it updates the *currently tracked* item's state.
        # The existing notification below might be slightly delayed if cache_media_info updates self.movie_name etc.
        # For now, let's keep it to ensure a notification is sent.
        display_text = f"Playing: '{self.movie_name}'" # self.movie_name might have been updated by cache_media_info
        if self.media_type in ['show', 'anime']: # self.media_type might have been updated
            suffix = self._build_episode_display_suffix()
            if suffix:
                display_text += suffix
        elif self.media_type == 'movie' and final_year_for_cache:
            display_text += f" ({final_year_for_cache})" # Use potentially updated year

        media_label = (self.media_type or 'media').capitalize()
        self._send_notification(f"{media_label} Identified", display_text, online_only=True)
        self._clear_backlog_entry_if_temp_identified()

    def _identify_movie(self, title_to_search):
        """
        Identifies a movie using Simkl /search/movie.
        `title_to_search` is the raw title detected from filename or window.
        """
        if not self.client_id or not self.access_token:
            logger.warning("Cannot identify movie by title: Missing Client ID or Access Token.")
            return

        # If we already have a Simkl ID for the currently tracking item, skip redundant API calls
        if self.simkl_id and self.movie_name and self.currently_tracking == title_to_search:
            logger.info(f"Skipping redundant title search for '{title_to_search}': Already identified as '{self.movie_name}' (ID: {self.simkl_id})")
            return

        cache_key = title_to_search.lower() # Use raw title for this initial cache lookup
        cached_info = self._get_valid_cached_info(cache_key, raw_title=title_to_search)
        if cached_info:
            logger.info(f"Using cached Simkl info for movie title '{title_to_search}': ID {cached_info['simkl_id']}")
            self._apply_cached_info_to_state(cached_info)
            return
        
        if not is_internet_connected():
            logger.warning(f"Offline: Cannot identify movie '{title_to_search}' via Simkl API.")
            # Add to backlog for later identification if not already handled by _cache_initial_offline_info
            # _cache_initial_offline_info handles simple offline caching.
            # This specific backlog add is for items that *need online identification*.
            backlog_id_key = f"identify_{cache_key}"
            if not self.backlog_cleaner.get_pending().get(backlog_id_key): # Avoid duplicate backlog entries
                backlog_added = self.backlog_cleaner.add(
                    backlog_id_key,
                    title_to_search, # Store the title that needs searching
                    additional_data={
                        "type": "identification_pending",
                        "original_title": title_to_search,
                        "media_type_guess": "movie", # Assume movie for title search
                        "original_filepath": self.current_filepath
                    }
                )
                if backlog_added:
                    self._send_notification(
                        "Offline: Movie Needs Identification",
                        f"'{title_to_search}' will be identified by Simkl when online.",
                        offline_only=True
                    )
            return

        retry_after = self._movie_search_retry_after.get(cache_key, 0.0)
        if time.time() < retry_after:
            return
        self._movie_search_retry_after[cache_key] = time.time() + self.MOVIE_SEARCH_RETRY_INTERVAL
        logger.info(f"Attempting Simkl movie search for: '{title_to_search}'")
        try:
            # Use file search directly if filepath is available, otherwise fall back to title search
            results = search_movie(title_to_search, self.client_id, self.access_token)
            if results:
                if not self._simkl_movie_result_matches_title(results, title_to_search):
                    logger.warning(f"Simkl movie search for '{title_to_search}' returned an incompatible result. Not caching/scrobbling it.")
                    return
                # search_movie can return a list or a single movie dict
                # _process_simkl_search_result handles both list (takes first) and dict
                self._process_simkl_search_result(results, title_to_search, cache_key, self.VALIDATED_MOVIE_SEARCH_SOURCE)
            else:
                logger.warning(f"Simkl movie search for '{title_to_search}' returned no results.")
        except RequestException as e:
            logger.warning(f"Network error during Simkl movie search for '{title_to_search}': {e}")
        except Exception as e:
            logger.error(f"Error during Simkl movie search for '{title_to_search}': {e}", exc_info=True)

    def _clear_backlog_entry_if_temp_identified(self):
        """Removes a temporary 'identification_pending' backlog entry if the current item was resolved from it."""
        if not self.currently_tracking or not self.simkl_id: # Must have a current item and a resolved Simkl ID
            return

        # The key for 'identification_pending' items is f"identify_{original_title_lower}"
        original_title_lower = self.currently_tracking.lower() # currently_tracking holds the raw title
        backlog_item_key_to_check = f"identify_{original_title_lower}"

        pending_item_data = self.backlog_cleaner.get_pending().get(backlog_item_key_to_check)

        if pending_item_data and pending_item_data.get("type") == "identification_pending":
            # Ensure it's the correct item by original_title if available
            if pending_item_data.get("original_title", "").lower() == original_title_lower:
                if self.backlog_cleaner.remove(backlog_item_key_to_check):
                    logger.info(f"Removed temporary backlog entry '{backlog_item_key_to_check}' for identified movie '{self.movie_name or self.currently_tracking}'.")
                else:
                    logger.warning(f"Attempted to remove temp backlog entry '{backlog_item_key_to_check}', but it was already gone.")
            else:
                logger.debug(f"Temp backlog entry '{backlog_item_key_to_check}' original title mismatch. Not removing.")
        else:
            logger.debug(f"No 'identification_pending' backlog entry found for '{original_title_lower}'.")


    def _is_local_rewatch(self, simkl_id, media_type, season, episode):
        """Best-effort check if this item already exists in local watch history."""
        if not simkl_id or not media_type:
            return False

        if self.watch_history is None:
            self.watch_history = WatchHistoryManager(self.app_data_dir)

        entry = self.watch_history.get_entry(simkl_id, media_type=media_type)
        if not entry:
            return False

        if media_type == 'movie':
            return True

        if media_type in ['show', 'anime']:
            if episode is None:
                return False

            entry_season = entry.get('season')
            entry_episode = entry.get('episode')
            if entry_episode == episode and (season is None or entry_season == season):
                return True

            for watched_episode in entry.get('episodes', []):
                if watched_episode.get('number') == episode and (
                    season is None or watched_episode.get('season') == season
                ):
                    return True

        return False

    @staticmethod
    def _get_sync_counts(sync_result):
        """Extract added/not_found counts from a /sync/history response payload."""
        if not isinstance(sync_result, dict):
            return None, None

        added = sync_result.get("added") or {}
        not_found = sync_result.get("not_found") or {}

        added_count = 0
        not_found_count = 0

        for key in ("movies", "shows", "episodes"):
            value = added.get(key)
            if isinstance(value, int):
                added_count += value
            elif isinstance(value, list):
                added_count += len(value)

            value = not_found.get(key)
            if isinstance(value, list):
                not_found_count += len(value)

        return added_count, not_found_count


    def _attempt_add_to_history(self):
        """
        Attempts to add the currently tracked media to Simkl history or backlog.
        Sets self.completed on success or when added to backlog.
        """
        sync_key = (
            str(self.simkl_id), self.media_type,
            coerce_media_number(self.season), coerce_media_number(self.episode)
        )
        if sync_key in self._synced_history_keys:
            # Tray retry clears completed to allow correcting an identification, but
            # the same accepted identity must not become a second watch this session.
            self.completed = True
            return False
        display_title = self.movie_name or self.currently_tracking # Use official name if known
        # Cache key for cooldown tracking: prefer filepath, fallback to raw title
        cache_key_for_cooldown = (
            os.path.basename(self.current_filepath).lower()
            if self.current_filepath
            else (self.currently_tracking or "").lower()
        )
        current_time = time.time()
        cooldown_period = 300 # 5 minutes

        if self.completed:
            logger.debug(f"'{display_title}' already marked as complete/backlogged. Skipping history add.")
            return False

        if self.last_backlog_attempt_time.get(cache_key_for_cooldown) and \
           (current_time - self.last_backlog_attempt_time[cache_key_for_cooldown] < cooldown_period):
            logger.info(f"Recently attempted to backlog '{display_title}'. Cooldown active. Marking complete and skipping.")
            self.completed = True # Ensure it's marked complete if in cooldown from backlog add
            return False

        if not self.client_id or not self.access_token:
            logger.error(f"Cannot add '{display_title}' to history: missing API credentials.")
            if self.simkl_id: # If we have an ID, we can backlog it
                self._add_to_backlog_due_to_issue(
                    self.simkl_id, display_title, "missing_credentials",
                    {"simkl_id": self.simkl_id, "type": self.media_type, "season": self.season, "episode": self.episode}
                )
                self._send_notification("Auth Error", f"'{display_title}' needs sync (missing creds). Added to backlog.", critical=True)
            return False

        # --- Identification Check ---
        if not self.simkl_id:
            # Try to use guessit fallback info if no Simkl ID
            cached_fallback_info = self.media_cache.get(cache_key_for_cooldown)
            if cached_fallback_info and cached_fallback_info.get("source", "").startswith("guessit_fallback"):
                logger.info(f"'{display_title}' has no Simkl ID. Using guessit fallback for backlog.")
                # Use filepath as backlog key for guessit items, or a guessit-prefixed key
                backlog_key = self.current_filepath if self.current_filepath else f"guessit_{cache_key_for_cooldown}"
                guessit_title_for_backlog = cached_fallback_info.get("movie_name", display_title)
                backlog_data = {
                    "title": guessit_title_for_backlog,
                    "type": cached_fallback_info.get("type", "episode"), # guessit type
                    "season": cached_fallback_info.get("season"),
                    "episode": cached_fallback_info.get("episode"),
                    "year": cached_fallback_info.get("year"),
                    "original_filepath": self.current_filepath, # Critical for later re-identification
                    "source": "guessit_for_backlog"
                }
                self._add_to_backlog_due_to_issue(backlog_key, guessit_title_for_backlog, "guessit_fallback", backlog_data)
                self._send_notification("Offline: Added to Backlog (Filename Data)", f"'{guessit_title_for_backlog}' needs sync.", offline_only=True)
            elif not is_internet_connected():
                # Offline, no Simkl ID, no guessit fallback suitable for backlog
                import uuid
                temp_id = f"temp_{str(uuid.uuid4())[:8]}"
                logger.info(f"Offline and unidentified: Adding '{display_title}' to backlog with temp ID {temp_id}")
                backlog_data = {
                    "simkl_id": temp_id, # This is the item_key for the backlog
                    "title": display_title, # Raw title
                    "type": self.media_type or 'unknown', # Initial guessit type or unknown
                    "season": self.season, # From guessit if available
                    "episode": self.episode, # From guessit if available
                    "original_filepath": self.current_filepath,
                    "source": "temp_id_offline_unidentified"
                }
                self._add_to_backlog_due_to_issue(temp_id, display_title, "temp_id_offline", backlog_data)
                self._send_notification("Offline: Added to Backlog (Temp ID)", f"'{display_title}' needs sync.", offline_only=True)
            else: # Online, but no Simkl ID and no suitable fallback
                logger.info(f"Cannot add '{display_title}' to history yet: Simkl ID unknown and no suitable fallback. Will retry identification.")
            return False # Return false whether backlogged or just waiting for ID

        # --- Internet Connection Check (Now that we have a Simkl ID) ---
        if not is_internet_connected():
            logger.warning(f"Offline: Adding '{display_title}' (ID: {self.simkl_id}) to backlog.")
            # Only allow rewatch in backlog if user is Pro/VIP
            allow_rewatch = False
            if self.is_pro_or_vip():
                allow_rewatch = get_setting('allow_rewatch', True)
            
            self._add_to_backlog_due_to_issue(
                self.simkl_id, display_title, "offline_with_id",
                {"simkl_id": self.simkl_id, "type": self.media_type, "season": self.season, "episode": self.episode, "allow_rewatch": allow_rewatch}
            )
            self._send_notification("Offline: Added to Backlog", f"'{display_title}' will sync when online.", offline_only=True)
            return False

        # --- Ensure Season/Episode for Shows/Anime (Simkl Type) ---
        if self.media_type in ['show', 'anime'] and (self.season is None or self.episode is None):
            logger.warning(f"Attempting to sync {self.media_type} '{display_title}' but missing season/episode. Trying to resolve.")
            self._resolve_missing_season_episode(cache_key_for_cooldown) # Tries to update self.season/episode
            if self.media_type == 'show' and (self.season is None or self.episode is None):
                logger.error(f"Failed to resolve S/E for show '{display_title}'. Cannot sync.")
                # Optionally backlog here if resolution consistently fails. For now, just fail the attempt.
                return False
            if self.media_type == 'anime' and self.episode is None:
                 logger.error(f"Failed to resolve episode for anime '{display_title}'. Cannot sync.")
                 return False

        # --- Construct Payload ---
        # Use self.watched_at if available, else None (handled in payload builder)
        watched_at = getattr(self, 'watched_at', None)
        payload = self._build_add_to_history_payload(watched_at=watched_at)
        if not payload:
            logger.error(f"Could not construct valid payload for '{display_title}' (Type: {self.media_type}, S:{self.season}, E:{self.episode}).")
            return False

        # --- Attempt API Call ---
        log_item_desc = f"{self.media_type} '{display_title}' (ID: {self.simkl_id})"
        if self.media_type in ['show', 'anime']:
            log_item_desc += f" S{self.season}E{self.episode}" if self.media_type == 'show' and self.season else f" E{self.episode}"

        try:
            # Enforce minimum watch time before syncing to history (applies to both first watch and rewatch)
            configured_min_time = get_setting("min_rewatch_watch_seconds", DEFAULT_MIN_REWATCH_WATCH_SECONDS)
            threshold = self.completion_threshold or 80.0
            min_watch_time = configured_min_time
            if self.total_duration_seconds and self.total_duration_seconds > 0:
                duration_threshold_time = self.total_duration_seconds * (float(threshold) / 100.0)
                min_watch_time = min(configured_min_time, duration_threshold_time)

            if self.watch_time < min_watch_time:
                logger.info(
                    f"Skipping history sync for '{display_title}': watch time "
                    f"({self.watch_time:.1f}s) < required threshold ({min_watch_time:.1f}s)."
                )
                return False

            # Only allow rewatch if user is Pro/VIP and allow_rewatch setting is enabled
            allow_rewatch = False
            if self.is_pro_or_vip():
                allow_rewatch = get_setting('allow_rewatch', True)
            
            is_rewatch = False
            if allow_rewatch:
                is_rewatch = self._is_local_rewatch(self.simkl_id, self.media_type, self.season, self.episode)

            result = add_to_history(payload, self.client_id, self.access_token, allow_rewatch=allow_rewatch)
            if result:
                self._synced_history_keys.add(sync_key)
                self.completed = True
                self._clear_saved_playback()
                self._log_playback_event("added_to_history_success", {"simkl_id": self.simkl_id, "type": self.media_type})
                self._store_in_watch_history(
                    self.simkl_id, self.currently_tracking, self.movie_name, # Raw, Official
                    media_type=self.media_type, season=self.season, episode=self.episode,
                    original_filepath=self.current_filepath
                )
                media_label = (self.media_type or 'media').capitalize()
                added_count, not_found_count = self._get_sync_counts(result)
                if added_count == 0 and not_found_count == 0:
                    self._send_notification(
                        f"{media_label} Already Watched",
                        f"'{display_title}' was already marked watched.",
                        online_only=True
                    )
                elif added_count and is_rewatch:
                    self._send_notification(
                        f"{media_label} Rewatch Recorded",
                        f"'{display_title}' rewatch added to Simkl.",
                        online_only=True
                    )
                else:
                    self._send_notification(f"{media_label} Synced", f"'{display_title}' added to Simkl.", online_only=True)
                if cache_key_for_cooldown in self.last_backlog_attempt_time:
                    del self.last_backlog_attempt_time[cache_key_for_cooldown]
                return True
            else: # API call made, but returned failure (e.g., Simkl error)
                logger.warning(f"Failed to add {log_item_desc} to Simkl history (API indicated failure). Adding to backlog.")
                self._add_to_backlog_due_to_issue(
                    self.simkl_id, display_title, "api_sync_fail",
                    {"simkl_id": self.simkl_id, "type": self.media_type, "season": self.season, "episode": self.episode, "error": "API_FAIL"}
                )
                self._send_notification("Online Sync Failed", f"'{display_title}' couldn't sync. Added to backlog.")
                return False
        except RequestException as e: # Network errors
            logger.warning(f"Network error adding {log_item_desc} to history: {e}. Adding to backlog.")
            self._add_to_backlog_due_to_issue(
                self.simkl_id, display_title, "api_network_error",
                {"simkl_id": self.simkl_id, "type": self.media_type, "season": self.season, "episode": self.episode, "error": str(e)}
            )
            self._send_notification("Sync Network Error", f"'{display_title}' couldn't sync. Added to backlog.")
            return False
        except Exception as e: # Other unexpected errors
            logger.error(f"Unexpected error adding {log_item_desc} to history: {e}", exc_info=True)
            self._add_to_backlog_due_to_issue(
                self.simkl_id, display_title, "api_exception",
                {"simkl_id": self.simkl_id, "type": self.media_type, "season": self.season, "episode": self.episode, "error": str(e)}
            )
            self._send_notification("Sync Error", f"Error syncing '{display_title}'. Added to backlog.")
            return False

    def _add_to_backlog_due_to_issue(self, item_key_for_backlog, title_for_backlog, reason_code, backlog_data_payload):
        """Helper to add item to backlog, set completed flag, and log."""
        # item_key_for_backlog is the Simkl ID, or filepath, or temp_id
        # backlog_data_payload is the 'additional_data' for backlog_cleaner.add
        
        # Ensure watched_at is always present in the backlog payload
        if 'watched_at' not in backlog_data_payload or not backlog_data_payload['watched_at']:
            # Use self.watched_at if available, else current UTC time
            watched_at = getattr(self, 'watched_at', None)
            if not watched_at:
                watched_at = datetime.now(timezone.utc).isoformat().replace('+00:00', 'Z')
            backlog_data_payload['watched_at'] = watched_at

        self.backlog_cleaner.add(item_key_for_backlog, title_for_backlog, additional_data=backlog_data_payload)
        
        # Use a consistent cache key for cooldown, based on current filepath or raw title
        cooldown_key = (
            os.path.basename(self.current_filepath).lower()
            if self.current_filepath
            else (self.currently_tracking or "").lower()
        )
        self.last_backlog_attempt_time[cooldown_key] = time.time()
        
        self.completed = True # Mark as "handled" for this playback session
        self._log_playback_event(f"added_to_backlog_{reason_code}", backlog_data_payload)


    def _resolve_missing_season_episode(self, cache_key):
        """Tries to find missing S/E from cache or filename for currently tracked item."""
        # Check cache first
        cached_info = self.media_cache.get(cache_key)
        if cached_info:
            if self.season is None and 'season' in cached_info: self.season = cached_info['season']
            if self.episode is None and 'episode' in cached_info: self.episode = cached_info['episode']
            if self.media_type == 'show' and self.season is not None and self.episode is not None: return
            if self.media_type == 'anime' and self.episode is not None: return

        # Try regex on filename if still missing
        source_for_regex = None
        if self.current_filepath:
            source_for_regex = os.path.basename(self.current_filepath)
        elif self.currently_tracking: # Fallback to raw title
            source_for_regex = self.currently_tracking

        if source_for_regex:
            patterns = [
                r'[sS](\d{1,3})[eE](\d{1,4})', r'(\d{1,3})x(\d{1,4})',
                r'[sS](\d{1,3}).?[eE]?(\d{1,4})', # S01.E01, S01E01, S01e01
                r'episode.*?(\d{1,4})', # "episode 01", "Episode.1" (captures episode only)
                r' (\d{1,4}) ', # Space-padded number, might be an episode for anime
            ]
            for pattern in patterns:
                match = re.search(pattern, source_for_regex, re.IGNORECASE)
                if match:
                    try:
                        if len(match.groups()) == 2: # Season and Episode
                            if self.season is None: self.season = int(match.group(1))
                            if self.episode is None: self.episode = int(match.group(2))
                        elif len(match.groups()) == 1: # Episode only
                            if self.episode is None: self.episode = int(match.group(1))
                        
                        logger.info(f"Resolved S/E from regex on '{source_for_regex}': S{self.season}, E{self.episode}")
                        # Update cache if resolved
                        if cached_info:
                            if self.season is not None: cached_info['season'] = self.season
                            if self.episode is not None: cached_info['episode'] = self.episode
                            self.media_cache.set(cache_key, cached_info)
                        break # Found a match
                    except ValueError:
                        logger.warning(f"Regex matched non-integer S/E in '{source_for_regex}' with pattern '{pattern}'")
                        # Reset to ensure partial matches don't cause issues
                        if len(match.groups()) == 2 and self.season is not None and not isinstance(self.season, int): self.season = None
                        if self.episode is not None and not isinstance(self.episode, int): self.episode = None


    def _build_add_to_history_payload(self, watched_at=None):
        """Constructs the payload for Simkl's add_to_history endpoint, with watched_at support."""
        if not self.simkl_id: return None
        
        try:
            # Ensure Simkl ID is an integer for the payload
            simkl_id_int = int(self.simkl_id)
            item_ids = {"simkl": simkl_id_int}
        except ValueError:
            logger.error(f"Invalid Simkl ID format for payload: {self.simkl_id}. Must be integer.")
            return None

        # Use provided watched_at or fallback to now (UTC, ISO8601)
        if not watched_at:
            watched_at = datetime.now(timezone.utc).isoformat().replace('+00:00', 'Z')

        payload = {}
        if self.media_type == 'movie':
            payload = {"movies": [{"ids": item_ids, "watched_at": watched_at}]}
        elif self.media_type == 'show':
            if self.season is not None and self.episode is not None:
                try:
                    payload = {
                        "shows": [{
                            "ids": item_ids,
                            "seasons": [{"number": int(self.season), "episodes": [{"number": int(self.episode), "watched_at": watched_at}]}]
                        }]
                    }
                except ValueError:
                    logger.error(f"Invalid S/E format for show payload: S{self.season}E{self.episode}")
                    return None
            else: return None # Missing S/E for show
        elif self.media_type == 'anime':
            # Anime payload might vary; Simkl API docs say episodes can be directly under show or under season.
            # Assuming direct episodes for simplicity if season is not robustly identified.
            # If Simkl API for anime consistently uses seasons, this might need adjustment or reliance on S/E resolution.
            if self.episode is not None:
                try:
                    anime_episode_payload = [{"number": int(self.episode), "watched_at": watched_at}]
                    show_item: Dict[str, Any] = {"ids": item_ids}
                    if self.season is not None: # If season is known, nest episode under it
                         show_item["seasons"] = [{"number": int(self.season), "episodes": anime_episode_payload}]
                    else: # Otherwise, episodes directly under show (common for OVAs or movies treated as anime episodes)
                         show_item["episodes"] = anime_episode_payload
                    payload = {"shows": [show_item]}
                except ValueError:
                    logger.error(f"Invalid E (or S) format for anime payload: S{self.season}E{self.episode}")
                    return None
            else: return None # Missing E for anime
        else:
            logger.error(f"Unknown media type for payload: {self.media_type}")
            return None
        return payload


    def _store_in_watch_history(self, simkl_id, original_title, resolved_title=None,
                                media_type=None, season=None, episode=None,
                                original_filepath=None, api_details_to_use=None):
        """Stores watched media in local history, enriching with API details if needed."""
        if not hasattr(self, 'watch_history'): # Should be initialized in __init__
            self.watch_history = WatchHistoryManager(self.app_data_dir)

        media_file_path_for_history = original_filepath or self.current_filepath
        
        # Cache key for fetching existing full details: prefer filepath, then resolved title, then original
        cache_key_for_details = None
        if media_file_path_for_history:
            cache_key_for_details = os.path.basename(media_file_path_for_history).lower()
        elif resolved_title:
            cache_key_for_details = resolved_title.lower()
        elif original_title:
            cache_key_for_details = original_title.lower()

        # Base info for history entry
        history_entry = {
            'simkl_id': simkl_id,
            'title': resolved_title or original_title, # Official Simkl title
            'original_title': original_title,       # Raw detected title
            'type': media_type or 'movie',          # Simkl type ('movie', 'show', 'anime')
            'season': season,
            'episode': episode,
            'watched_at': datetime.now(timezone.utc).isoformat().replace('+00:00', 'Z'),
            'ids': {'simkl': simkl_id} # Ensure base 'ids' with simkl_id
        }
        if media_file_path_for_history:
            history_entry['filepath_at_watch'] = media_file_path_for_history

        current_details = None
        details_source = "unknown"

        # 1. Try to get from media_cache first (should be freshest after backlog processing updates it)
        if cache_key_for_details:
            cached_full_info = self.media_cache.get(cache_key_for_details)
            if cached_full_info:
                if '_api_full_details' in cached_full_info and cached_full_info['_api_full_details']:
                    details_source = "media_cache_api_full_details"
                    current_details = cached_full_info['_api_full_details']
                    logger.info(f"Watch History: Using full API details from cache for '{history_entry['title']}' (ID: {simkl_id}).")
                elif cached_full_info.get('source', ''): # Check if it has any source, indicating it's populated
                    # Check if the source indicates it's from a Simkl API call (more reliable)
                    # or if it's a more complete entry (e.g., has overview or poster_url)
                    is_simkl_sourced = "simkl_" in cached_full_info.get('source', '')
                    has_rich_details = cached_full_info.get('overview') or cached_full_info.get('poster_url')
                    if is_simkl_sourced or has_rich_details:
                        details_source = "media_cache_populated"
                        current_details = cached_full_info # Use the cache entry
                        logger.info(f"Watch History: Using populated details from cache for '{history_entry['title']}' (ID: {simkl_id}, Source: {cached_full_info.get('source')}).")
                    else:
                        logger.info(f"Watch History: Cache entry for '{history_entry['title']}' (ID: {simkl_id}) found but deemed not rich enough (Source: {cached_full_info.get('source')}). Will try other sources.")


        # 2. If not in cache (or cache was insufficient), use provided api_details_to_use (from backlog resolution step)
        if not current_details and api_details_to_use:
            details_source = "provided_api_details_from_backlog_resolve"
            current_details = api_details_to_use
            logger.info(f"Watch History: Using provided API details from backlog resolution for '{history_entry['title']}' (ID: {simkl_id}).")
        
        # 3. If still no details, and online, fetch fresh from API
        if not current_details and is_internet_connected() and self.client_id and self.access_token:
            logger.info(f"Fetching details for watch history: '{history_entry['title']}' (ID: {simkl_id})")
            details_source = "live_api_fetch"
            try:
                if history_entry['type'] == 'movie':
                    current_details = get_movie_details(simkl_id, self.client_id, self.access_token)
                elif history_entry['type'] in ['show', 'anime']:
                    current_details = get_show_details(simkl_id, self.client_id, self.access_token)
                
                # If fetched, update cache using the centralized cache_media_info method
                if current_details and cache_key_for_details:
                    logger.info(f"Watch History: Fetched details for ID {simkl_id}. Updating cache via cache_media_info.")
                    # Poster ID processing
                    raw_poster_url_hist = current_details.get('poster')
                    self.cache_media_info(
                        original_title_key=cache_key_for_details,
                        simkl_id=simkl_id,
                        display_name=current_details.get('title', history_entry['title']),
                        media_type=current_details.get('type', history_entry['type']),
                        season=season, # Use season from parameters, API details might not have episode context
                        episode=episode, # Use episode from parameters
                        year=current_details.get('year'),
                        runtime_minutes=current_details.get('runtime'),
                        api_ids=current_details.get('ids'),
                        overview=current_details.get('overview'),
                        poster_url=raw_poster_url_hist,
                        source_description="simkl_api_watch_history_enrich",
                        original_filepath_if_any=media_file_path_for_history, # original_filepath passed to _store_in_watch_history
                        _api_full_details=current_details
                    )
            except Exception as e:
                logger.warning(f"Error fetching API details for watch history (ID: {simkl_id}): {e}")
                current_details = None # Ensure it's None on error

        # Populate history_entry with details if found/fetched
        if current_details:
            logger.debug(f"Using details from '{details_source}' for watch history ID {simkl_id}")
            history_entry['title'] = current_details.get('title', history_entry['title'])
            history_entry['year'] = current_details.get('year')
            history_entry['overview'] = current_details.get('overview')
            history_entry['type'] = current_details.get('type', history_entry['type']) # API type is canonical
            history_entry['poster_url'] = current_details.get('poster_url') or current_details.get('poster') # Prioritize poster_url
            
            # Runtime: from 'runtime' (minutes) in API details or 'duration_seconds' in cache
            runtime_minutes = None
            if 'runtime' in current_details:
                try: runtime_minutes = int(current_details['runtime'])
                except: pass
            elif 'duration_seconds' in current_details: # From cache
                try: runtime_minutes = int(current_details['duration_seconds'] / 60)
                except: pass
            history_entry['runtime'] = runtime_minutes

            # IDs: merge, prioritizing API details
            api_ids = current_details.get('ids', {})
            essential_ids = {k: v for k, v in api_ids.items() if k in ['simkl', 'imdb', 'tmdb', 'tvdb', 'mal', 'anilist'] and v}
            history_entry['ids'] = {**history_entry['ids'], **essential_ids} # Merge, API values overwrite
            if 'imdb' in history_entry['ids']: history_entry['imdb_id'] = history_entry['ids']['imdb'] # Convenience

        # Final type correction if S/E implies show/anime
        if (history_entry.get('season') is not None or history_entry.get('episode') is not None) and \
           history_entry.get('type') not in ['show', 'anime']:
            logger.info(f"Correcting history type to 'show' for '{history_entry['title']}' due to S/E presence.")
            history_entry['type'] = 'show' # Default to 'show' if S/E exists and type isn't already show/anime

        try:
            logger.debug(f"Adding to local watch history: ID {simkl_id}, Title: '{history_entry['title']}', Type: {history_entry['type']}")
            self.watch_history.add_entry(history_entry, media_file_path=media_file_path_for_history)
        except Exception as e:
            logger.error(f"Error storing in local watch history (ID: {simkl_id}): {e}", exc_info=True)


    def remove_failed_backlog_items(self):
        """
        Remove backlog items that have permanently failed (exceeded MAX_BACKLOG_ATTEMPTS).
        Returns the number of items removed.
        """
        removed_count = 0
        
        pending_items_dict = self.backlog_cleaner.get_pending()
        items_to_remove = []
        
        for item_key, item_data in pending_items_dict.items():
            attempt_count = item_data.get("attempt_count", 0)
            if attempt_count >= self.MAX_BACKLOG_ATTEMPTS:
                items_to_remove.append((item_key, item_data))
        
        for item_key, item_data in items_to_remove:
            title = item_data.get("title", item_key)
            attempt_count = item_data.get("attempt_count", 0)
            logger.info(f"[Backlog] Removing permanently failed item: '{title}' (Key: {item_key}, Attempts: {attempt_count})")
            self.backlog_cleaner.remove(item_key)
            # Clean up any notification throttle data for this item
            self._backlog_notification_throttle.pop(item_key, None)
            removed_count += 1
        
        if removed_count > 0:
            logger.info(f"[Backlog] Removed {removed_count} permanently failed items from backlog.")
        
        return removed_count

    def process_backlog(self):
        """Processes pending backlog items: identifies, resolves, and syncs to Simkl."""
        BASE_RETRY_DELAY_SECONDS = 60 # 1 minute

        if not self.client_id or not self.access_token:
            logger.warning("[Backlog] Missing credentials. Cannot process.")
            self._send_notification("Simkl Backlog Sync", "Missing API credentials to process backlog.")
            return {'processed': 0, 'attempted': 0, 'failed': True, 'reason': 'Missing credentials'}

        if not is_internet_connected():
            logger.info("[Backlog] No internet. Sync deferred.")
            return {'processed': 0, 'attempted': 0, 'failed': False, 'reason': 'Offline'}

        pending_items_dict = self.backlog_cleaner.get_pending()
        if not pending_items_dict:
            return {'processed': 0, 'attempted': 0, 'failed': False, 'reason': 'No items'}

        # Clean up items that have permanently failed before processing
        removed_count = self.remove_failed_backlog_items()
        if removed_count > 0:
            # Refresh the pending items after cleanup
            pending_items_dict = self.backlog_cleaner.get_pending()
            if not pending_items_dict:
                logger.info(f"[Backlog] All {removed_count} items were permanently failed and removed. Nothing left to process.")
                return {'processed': 0, 'attempted': 0, 'failed': False, 'reason': 'All items permanently failed'}

        logger.info(f"[Backlog] Processing {len(pending_items_dict)} items...")
        # Send start notification - simplified message
        self._send_notification("Simkl Backlog Sync", f"{len(pending_items_dict)} items ready to sync")
        success_count = 0
        attempted_this_cycle = 0
        failure_this_cycle = False
        current_time = time.time()

        items_to_process_keys = list(pending_items_dict.keys()) # Iterate over a copy

        for item_key in items_to_process_keys:
            item_data = pending_items_dict.get(item_key) # Get current data for this key

            if not isinstance(item_data, dict):
                logger.warning(f"[Backlog] Invalid item data for key '{item_key}'. Skipping.")
                failure_this_cycle = True
                continue

            display_title = item_data.get("title", item_key) # For logging

            # Concurrency check: ensure only one thread processes an item
            with self._processing_lock:
                if item_key in self._processing_backlog_items:
                    logger.info(f"[Backlog] Item '{display_title}' (Key: {item_key}) already being processed. Skipping.")
                    continue
                self._processing_backlog_items.add(item_key)
            
            try:
                attempt_count = item_data.get("attempt_count", 0)
                last_attempt_ts = item_data.get("last_attempt_timestamp")

                if attempt_count >= self.MAX_BACKLOG_ATTEMPTS:
                    # This should rarely happen now since we remove failed items at the start
                    logger.debug(f"[Backlog] Item '{display_title}' (Key: {item_key}) max attempts reached. Removing permanently.")
                    self.backlog_cleaner.remove(item_key)
                    self._backlog_notification_throttle.pop(item_key, None)
                    continue

                if last_attempt_ts:
                    retry_delay = BASE_RETRY_DELAY_SECONDS * (2 ** min(attempt_count, 6)) # Cap exponential backoff
                    if current_time - last_attempt_ts < retry_delay:
                        logger.debug(f"[Backlog] Item '{display_title}' (Key: {item_key}) in retry cooldown. Skipping.")
                        continue
                
                attempted_this_cycle += 1
                logger.info(f"[Backlog] Attempting item '{display_title}' (Key: {item_key}, Attempt: {attempt_count + 1})")

                # --- Step 1: Resolve Item ID if Necessary ---
                # This updates item_data with resolved simkl_id, type, title, S/E
                resolution_success, item_data, api_error_msg = self._resolve_backlog_item_identity(item_key, item_data)
                
                if not resolution_success and api_error_msg == "file_search_rate_limited":
                    logger.warning(f"[Backlog] Skipping '{display_title}' (Key: {item_key}): file search limit exceeded until manual retry.")
                    self.backlog_cleaner.update_item(item_key, {
                        'last_attempt_timestamp': current_time,
                        'last_error': "File search limit exceeded until manual retry"
                    })
                    failure_this_cycle = True
                    continue # To next item without consuming a backlog retry attempt

                if not resolution_success:
                    logger.warning(f"[Backlog] Failed to resolve identity for '{display_title}' (Key: {item_key}): {api_error_msg}")
                    # Removed individual error notification - only log the error
                    self.backlog_cleaner.update_item(item_key, {
                        'attempt_count': attempt_count + 1,
                        'last_attempt_timestamp': current_time,
                        'last_error': api_error_msg or "Identity resolution failed"
                    })
                    failure_this_cycle = True
                    continue # To next item

                # --- Step 2: Prepare for Simkl Sync (item_data is now resolved) ---
                simkl_id_to_sync = item_data.get('simkl_id')
                media_type_to_sync = item_data.get('type')
                title_to_sync = item_data.get('title', display_title)
                season_to_sync = item_data.get('season')
                episode_to_sync = item_data.get('episode')
                original_filepath_from_backlog = item_data.get('original_filepath') or \
                                                 (item_key if os.path.exists(str(item_key)) else None)
                watched_at_to_sync = item_data.get('watched_at') # Extract watched_at from backlog item

                if not simkl_id_to_sync or not media_type_to_sync:
                    logger.error(f"[Backlog] Resolved item '{title_to_sync}' missing Simkl ID or Type. Cannot sync.")
                    # Removed individual error notification - only log the error
                    self.backlog_cleaner.update_item(item_key, {
                        'attempt_count': attempt_count + 1, 'last_attempt_timestamp': current_time,
                        'last_error': "Resolved item missing ID/Type"
                    })
                    failure_this_cycle = True
                    continue

                # --- Step 3: Construct Payload and Sync ---
                # Use a temporary scrobbler state for payload building
                # This is a bit of a hack but reuses the payload logic.
                # A more direct payload builder for backlog items might be cleaner.
                temp_state_simkl_id = self.simkl_id
                temp_state_media_type = self.media_type
                temp_state_season = self.season
                temp_state_episode = self.episode
                
                self.simkl_id = simkl_id_to_sync
                self.media_type = media_type_to_sync
                self.season = season_to_sync
                self.episode = episode_to_sync
                
                payload = self._build_add_to_history_payload(watched_at=watched_at_to_sync) # Pass watched_at

                # Restore original scrobbler state
                self.simkl_id = temp_state_simkl_id
                self.media_type = temp_state_media_type
                self.season = temp_state_season
                self.episode = temp_state_episode

                if not payload:
                    logger.error(f"[Backlog] Failed to build payload for '{title_to_sync}' (ID: {simkl_id_to_sync}). Error in item data.")
                    # Removed individual error notification - only log the error
                    self.backlog_cleaner.update_item(item_key, {
                        'attempt_count': attempt_count + 1, 'last_attempt_timestamp': current_time,
                        'last_error': "Payload build failed"
                    })
                    failure_this_cycle = True
                    continue

                sync_api_error = None
                try:
                    logger.info(f"[Backlog] Syncing '{title_to_sync}' (ID: {simkl_id_to_sync}, Type: {media_type_to_sync}) to Simkl.")
                    
                    # Use the allow_rewatch intent stored in the backlog item, 
                    # falling back to current settings if not present.
                    allow_rewatch_intent = item_data.get('allow_rewatch', get_setting('allow_rewatch', True))
                    
                    sync_result = add_to_history(payload, self.client_id, self.access_token, allow_rewatch=allow_rewatch_intent)                    
                    if sync_result:                        
                        success_count += 1
                        logger.info(f"[Backlog] Successfully synced '{title_to_sync}'. Removing from backlog.")

                        # After successful sync, fetch and cache additional details
                        cache_key_for_update = (os.path.basename(original_filepath_from_backlog).lower()
                                                if original_filepath_from_backlog
                                                else title_to_sync.lower())
                        self._fetch_and_update_cache_with_full_details(
                            simkl_id_to_sync,
                            media_type_to_sync,
                            cache_key_for_update,
                            title_to_sync
                        )
                        
                        # Store in local watch history with potentially enriched details
                        # item_data should have the resolved title, type, S/E from _resolve_backlog_item_identity
                        # and cache should now be updated with full details
                        self._store_in_watch_history(
                            simkl_id_to_sync,
                            item_data.get('original_title', title_to_sync), # original detected title
                            title_to_sync, # resolved title
                            media_type=media_type_to_sync,
                            season=season_to_sync,
                            episode=episode_to_sync,
                            original_filepath=original_filepath_from_backlog,
                            api_details_to_use=item_data.get('_api_details_for_history') # Pass if _resolve fetched them
                        )
                        self.backlog_cleaner.remove(item_key)
                    else:
                        sync_api_error = "Simkl API add_to_history call failed (returned False/None)."
                except RequestException as e:
                    sync_api_error = f"Network error during Simkl sync: {e}"
                except Exception as e:
                    sync_api_error = f"Unexpected error during Simkl sync: {e}"
                    logger.error(f"[Backlog] {sync_api_error} for '{title_to_sync}'", exc_info=True)

                if sync_api_error:
                    logger.warning(f"[Backlog] Sync failed for '{title_to_sync}': {sync_api_error}")
                    # Removed individual error notification - only log the error
                    self.backlog_cleaner.update_item(item_key, {
                        'attempt_count': attempt_count + 1,
                        'last_attempt_timestamp': current_time,
                        'last_error': sync_api_error
                    })
                    failure_this_cycle = True

            finally:
                with self._processing_lock:
                    if item_key in self._processing_backlog_items:
                        self._processing_backlog_items.remove(item_key)
        
        # Summary Notifications - simplified format
        if not pending_items_dict: # Should have been caught by initial check if backlog was empty
            pass # No notification needed here as initial check handles it.
        elif attempted_this_cycle > 0:
            failed_count = attempted_this_cycle - success_count
            if failed_count == 0:
                # All items synced successfully
                self._send_notification("Simkl Backlog Sync", f"{success_count} items synced")
            else:
                # Some items failed
                self._send_notification("Simkl Backlog Sync", f"{success_count} items synced, {failed_count} items failed")

        return {'processed': success_count, 'attempted': attempted_this_cycle, 'failed': failure_this_cycle}

    def _resolve_backlog_item_identity(self, item_key, item_data):
        """
        Attempts to resolve the Simkl ID and full details for a backlog item.
        Updates item_data in place if successful.
        Returns: (success_bool, updated_item_data, error_message_str_or_none)
        """
        original_id_in_backlog = item_data.get("simkl_id", item_key) # item_key might be filepath or temp_id
        title_from_backlog = item_data.get("title")
        media_type_from_backlog = item_data.get("type") # Original type from backlog
        original_filepath = item_data.get("original_filepath") or \
                            (item_key if os.path.exists(str(item_key)) else None) # If item_key is a path
        
        # If already a valid Simkl ID, just enrich details if needed
        if isinstance(original_id_in_backlog, int) or (isinstance(original_id_in_backlog, str) and original_id_in_backlog.isdigit()):
            resolved_simkl_id = int(original_id_in_backlog)
            # Fetch full details to confirm type and get official title, S/E
            logger.info(f"[Backlog Resolve] Item '{title_from_backlog}' (ID: {resolved_simkl_id}) has Simkl ID. Fetching details.")
            api_details = None
            try:
                if media_type_from_backlog == 'movie': # Use backlog type as hint
                    api_details = get_movie_details(resolved_simkl_id, self.client_id, self.access_token)
                elif media_type_from_backlog in ['show', 'anime', 'episode']: # 'episode' is guessit type
                    api_details = get_show_details(resolved_simkl_id, self.client_id, self.access_token)
                else: # Unknown type, try show details as a common case, or try to guess from title
                    logger.warning(f"[Backlog Resolve] Unknown type '{media_type_from_backlog}' for ID {resolved_simkl_id}. Trying show details.")
                    api_details = get_show_details(resolved_simkl_id, self.client_id, self.access_token)
                    if not api_details: # If show fails, try movie
                         api_details = get_movie_details(resolved_simkl_id, self.client_id, self.access_token)
                
                if api_details:
                    item_data['simkl_id'] = resolved_simkl_id
                    item_data['title'] = api_details.get('title', title_from_backlog)
                    item_data['type'] = api_details.get('type', media_type_from_backlog) # API type is canonical
                    if item_data['type'] in ['show', 'anime']:
                        # If backlog item had S/E (e.g., from guessit), use it unless API provides better
                        # This part is tricky; Simkl's get_show_details doesn't return specific episode info
                        # We rely on the S/E stored in the backlog item if it was from /search/file or guessit
                        # If item_data['season'] or ['episode'] is None, it remains so.
                        pass 
                    item_data['_api_details_for_history'] = api_details # Store for watch history
                    return True, item_data, None
                else:
                    return False, item_data, f"Failed to fetch details for Simkl ID {resolved_simkl_id}"            
            except Exception as e:
                return False, item_data, f"API error fetching details for Simkl ID {resolved_simkl_id}: {e}"

        # --- Handle identification_pending, temp_id, guessit_ (filepath key), or filepath key directly ---
        search_term_title = item_data.get("original_title", title_from_backlog) # For title-based search
        media_type_guess = item_data.get("media_type_guess", media_type_from_backlog) # Hint for search
        
        logger.info(f"[Backlog Resolve] Attempting to identify item: Key='{item_key}', Title='{search_term_title}', File='{original_filepath}', TypeHint='{media_type_guess}'")
        
        def _has_episode_pattern(title):
            """Check if title contains TV episode patterns like S01E02, 1x02, etc."""
            if not title:
                return False
            episode_patterns = [
                r'[sS]\d{1,3}[eE]\d{1,4}',  # S01E02, s1e2
                r'\d{1,3}x\d{1,4}',         # 1x02, 10x5
                r'[sS]\d{1,3}\.?[eE]?(\d{1,4})', # S01.E01, S01E01, S01e01
                r'episode.*?(\d{1,4})', # "episode 01", "Episode.1" (captures episode only)
                r' (\d{1,4}) ', # Space-padded number, might be an episode for anime
            ]
            for pattern in episode_patterns:
                if re.search(pattern, title, re.IGNORECASE):
                    return True
            return False
        
        api_search_result = None
        try:
            if original_filepath and media_type_guess in ['episode', 'show', 'anime']:
                if self._is_file_search_rate_limited(original_filepath):
                    self._skip_rate_limited_file_search(original_filepath)
                    return False, item_data, "file_search_rate_limited"

                self._record_file_search_attempt(original_filepath)
                api_search_result = search_file(original_filepath, self.client_id)
                if api_search_result and not self._simkl_file_result_matches_expected(api_search_result, original_filepath):
                    api_search_result = None
                elif api_search_result and not self._file_search_result_is_preferred(api_search_result, original_filepath):
                    api_search_result = None
                elif api_search_result:
                    api_search_result = self._add_filename_episode_context_to_result(api_search_result, original_filepath)
                if not api_search_result and media_type_guess in ['episode', 'show', 'anime']:
                    for candidate in self._file_search_variant_candidates(original_filepath, include_original=False):
                        api_search_result = search_file(candidate, self.client_id)
                        if api_search_result and self._file_search_result_is_preferred(api_search_result, original_filepath):
                            api_search_result = self._add_filename_episode_context_to_result(api_search_result, original_filepath)
                            break
                        api_search_result = None
                if api_search_result:
                    self.clear_file_search_rate_limit(original_filepath)
            elif media_type_guess in ['episode', 'show', 'anime'] or _has_episode_pattern(search_term_title):
                # Use episode-appropriate search even without filepath if title suggests it's an episode
                logger.info(f"[Backlog Resolve] Title '{search_term_title}' appears to be TV/anime episode, using file search method")
                # For episodes without filepath, we can try using the title as if it were a filename
                # This works because search_file can handle titles that look like episode filenames
                if self._is_file_search_rate_limited(search_term_title):
                    self._skip_rate_limited_file_search(search_term_title)
                    return False, item_data, "file_search_rate_limited"

                self._record_file_search_attempt(search_term_title)
                api_search_result = search_file(search_term_title, self.client_id)
                if api_search_result and not self._simkl_file_result_matches_expected(api_search_result, search_term_title):
                    api_search_result = None
                elif api_search_result:
                    api_search_result = self._add_filename_episode_context_to_result(api_search_result, search_term_title)
                    self.clear_file_search_rate_limit(search_term_title)
            elif media_type_guess == 'movie':
                api_search_result = search_movie(search_term_title, self.client_id, self.access_token)
                if api_search_result and not self._simkl_movie_result_matches_title(api_search_result, search_term_title):
                    api_search_result = None
            elif not original_filepath:
                # Fallback: no filepath and no clear type hint - try movie search
                logger.info(f"[Backlog Resolve] No filepath and ambiguous type, defaulting to movie search for '{search_term_title}'")
                api_search_result = search_movie(search_term_title, self.client_id, self.access_token)
                if api_search_result and not self._simkl_movie_result_matches_title(api_search_result, search_term_title):
                    api_search_result = None
            else: # Should not happen if logic is sound
                 return False, item_data, "Could not determine search method for backlog item."
        except Exception as e:
            return False, item_data, f"API search failed: {e}"

        if not api_search_result:
            return False, item_data, "Simkl API search yielded no results."

        # Process search result (similar to _process_simkl_search_result but for backlog context)
        # This should populate item_data with 'simkl_id', 'title', 'type', 'season', 'episode'
        # And potentially '_api_details_for_history' if the search result is detailed enough
        # For simplicity, assume search_file/search_movie returns structure handled by _process_simkl_search_result logic
        # We need to adapt it to update item_data instead of self state.

        # Simplified extraction for backlog resolution:
        found_media_item = None
        found_simkl_type = None
        found_episode_details = {}

        if 'show' in api_search_result:
            found_media_item = api_search_result['show']
            found_simkl_type = found_media_item.get('type', 'show')
            found_episode_details = api_search_result.get('episode', {})
        elif 'movie' in api_search_result:
            found_media_item = api_search_result['movie']
            found_simkl_type = 'movie'
        elif isinstance(api_search_result, list) and api_search_result:
            first_res = api_search_result[0]
            if 'movie' in first_res: found_media_item = first_res['movie']; found_simkl_type = 'movie'
            elif first_res.get('type') == 'movie': found_media_item = first_res; found_simkl_type = 'movie'
        elif isinstance(api_search_result, dict) and api_search_result.get('type') == 'movie':
            found_media_item = api_search_result; found_simkl_type = 'movie'

        if not (found_media_item and found_media_item.get('ids', {}).get('simkl')):
            return False, item_data, "Search result parsing failed or no Simkl ID found."

        item_data['simkl_id'] = int(found_media_item['ids']['simkl'])
        item_data['title'] = found_media_item.get('title', search_term_title)
        item_data['type'] = found_simkl_type
        item_data['_api_details_for_history'] = found_media_item # Store for history if needed

        if found_simkl_type in ['show', 'anime']:
            item_data['season'] = found_episode_details.get('season') # May be None
            item_data['episode'] = found_episode_details.get('episode') # May be None
            # Convert to int if not None
            if item_data['season'] is not None:
                try:
                    item_data['season'] = int(item_data['season'])
                except (ValueError, TypeError):
                    item_data['season'] = None
            if item_data['episode'] is not None:
                try:
                    item_data['episode'] = int(item_data['episode'])
                except (ValueError, TypeError):
                    item_data['episode'] = None
        else: # Movie
            item_data['season'] = None
            item_data['episode'] = None
        
        logger.info(f"[Backlog Resolve] Successfully resolved '{search_term_title}' to ID {item_data['simkl_id']}, Title '{item_data['title']}', Type '{item_data['type']}'")
        return True, item_data, None


    def start_offline_sync_thread(self, interval_seconds=120):
        """Start a background thread to periodically sync backlog when online."""
        if hasattr(self, '_offline_sync_thread') and self._offline_sync_thread.is_alive():
            logger.debug("Offline sync thread already running.")
            return
            
        def sync_loop():
            logger.info("Offline sync thread started.")
            while True:
                try:
                    # Check internet connection before attempting to get pending items
                    if is_internet_connected():
                        if self.backlog_cleaner.has_pending_items(): # Efficient check
                            logger.info("[Offline Sync Thread] Internet detected. Checking backlog...")
                            result = self.process_backlog() # process_backlog itself checks connection again
                            
                            if isinstance(result, dict):
                                processed = result.get('processed', 0)
                                attempted = result.get('attempted', 0)                                
                                if processed > 0:
                                    logger.info(f"[Offline Sync Thread] Synced {processed} of {attempted} items from backlog.")
                                    # Show notification for automatic backlog sync completion (showing only count)
                                    self._send_notification(
                                        "Simkl Backlog Sync Complete",
                                        f"Successfully synced {processed} item(s) from your backlog.",
                                        online_only=True
                                    )
                                elif attempted > 0 : # Attempted but none succeeded
                                    logger.info(f"[Offline Sync Thread] Attempted {attempted} backlog items, none synced this cycle.")
                        else:
                            logger.debug("[Offline Sync Thread] Internet detected, but no backlog items to process.")
                    else:
                        logger.debug("[Offline Sync Thread] Still offline. Will retry later.")
                except Exception as e:
                    logger.error(f"[Offline Sync Thread] Error during backlog sync loop: {e}", exc_info=True)
                
                # Wait for the_interval_seconds regardless of outcome
                time.sleep(interval_seconds)
                
        self._offline_sync_thread = threading.Thread(target=sync_loop, daemon=True, name="OfflineSyncThread")
        self._offline_sync_thread.start()

    def cache_media_info(self, original_title_key, simkl_id, display_name, media_type='movie',
                         season=None, episode=None, year=None, runtime_minutes=None,
                         api_ids=None, overview=None, poster_url=None, # Changed from poster_url
                         source_description=None, season_display=None, episode_display=None,
                         original_filepath_if_any=None, _api_full_details=None,
                         episode_title=None):
        """
        Caches detailed media info, consolidating by Simkl ID and merging data.
        `original_title_key` is the key for this specific caching attempt (e.g., filename or raw title).
        """
        if not original_title_key or not simkl_id:
            logger.warning("Cannot cache media info: Missing original_title_key or Simkl ID.")
            return

        try:
            simkl_id = int(simkl_id) # Ensure simkl_id is an integer
        except (ValueError, TypeError):
            logger.warning(f"Cannot cache media info: Invalid Simkl ID format '{simkl_id}'. Must be integer-convertible.")
            return

        cache_key_to_use = original_title_key.lower()

        # Initialize local variables for fields that might be overridden by episode-specific data
        overview_for_cache = overview
        runtime_minutes_for_cache = runtime_minutes
        poster_url_for_cache = poster_url
        episode_title_for_cache = episode_title

        # Episode-specific override logic
        if media_type in ['show', 'anime'] and season is not None and episode is not None and \
           _api_full_details and isinstance(_api_full_details, dict):
            api_episodes_list = _api_full_details.get('episodes')
            if isinstance(api_episodes_list, list):
                for ep_api_data in api_episodes_list:
                    if isinstance(ep_api_data, dict) and \
                       ep_api_data.get('season') == season and \
                       ep_api_data.get('episode') == episode:
                        
                        logger.info(f"Found matching S{season}E{episode} in embedded API details for '{display_name}'.")
                        
                        ep_specific_runtime_min = ep_api_data.get('runtime')
                        if ep_specific_runtime_min is not None:
                            try:
                                runtime_minutes_for_cache = int(ep_specific_runtime_min)
                                logger.info(f"Using episode-specific runtime: {runtime_minutes_for_cache} mins.")
                            except (ValueError, TypeError):
                                logger.warning(f"Invalid episode-specific runtime format: {ep_specific_runtime_min}")
                                
                        ep_specific_overview = ep_api_data.get('overview')
                        if ep_specific_overview and ep_specific_overview.strip(): # Prioritize non-empty episode overview
                            overview_for_cache = ep_specific_overview
                            logger.info("Using episode-specific overview.")

                        ep_specific_title = ep_api_data.get('title') or ep_api_data.get('name')
                        if ep_specific_title and ep_specific_title.strip():
                            cleaned_ep_title = ep_specific_title.strip()
                            if not is_generic_episode_title(cleaned_ep_title):
                                episode_title_for_cache = cleaned_ep_title
                                logger.info(f"Using episode-specific title: '{episode_title_for_cache}'.")
                            else:
                                logger.info(f"Ignoring generic episode-specific title from API: '{cleaned_ep_title}'.")
                                if getattr(self, "_local_episode_title", None):
                                    episode_title_for_cache = self._local_episode_title
                                else:
                                    episode_title_for_cache = None
                        
                        # Poster is typically show-level, poster_url_for_cache (derived from poster_url param) is not changed here.
                        break # Found the matching episode
        
        # Prepare the new data, adding fields only if they have a meaningful value
        new_data_to_cache: Dict[str, Any] = {"simkl_id": simkl_id}
        if display_name: new_data_to_cache["movie_name"] = display_name
        if media_type: new_data_to_cache["type"] = media_type
        if year is not None: new_data_to_cache["year"] = year
        if overview_for_cache is not None: new_data_to_cache["overview"] = overview_for_cache
        if poster_url_for_cache is not None: new_data_to_cache["poster_url"] = poster_url_for_cache
        if source_description: new_data_to_cache["source"] = source_description
        else: new_data_to_cache["source"] = "updated_via_cache_media_info" # Default source if not specified

        if original_filepath_if_any: new_data_to_cache["original_filepath"] = original_filepath_if_any
        if _api_full_details: new_data_to_cache["_api_full_details"] = _api_full_details

        # Clean and add IDs
        current_api_ids = {"simkl": simkl_id} # Always ensure simkl id is in the 'ids' dict
        if api_ids and isinstance(api_ids, dict):
            current_api_ids.update({k: v for k, v in api_ids.items() if v})
        new_data_to_cache["ids"] = current_api_ids

        if media_type in ['show', 'anime']:
            if season is not None: new_data_to_cache["season"] = season
            if episode is not None: new_data_to_cache["episode"] = episode
            if season_display is not None: new_data_to_cache["season_display"] = season_display
            if episode_display is not None: new_data_to_cache["episode_display"] = episode_display
            if episode_title_for_cache and not is_generic_episode_title(episode_title_for_cache):
                new_data_to_cache["episode_title"] = episode_title_for_cache
            else:
                new_data_to_cache["episode_title"] = None
        
        duration_seconds_to_cache = None
        if runtime_minutes_for_cache: # Use the potentially episode-specific runtime
            try: duration_seconds_to_cache = int(runtime_minutes_for_cache) * 60
            except (ValueError, TypeError): pass
        
        # If self.total_duration_seconds is known from player for the current item, it's often more accurate
        # This check should happen AFTER episode-specific runtime is considered.
        # If player duration is available and this cache entry is for the currently playing item, prefer player duration.
        if self.total_duration_seconds is not None and self.currently_tracking and \
           (original_title_key.lower() == self.currently_tracking.lower() or \
            (original_filepath_if_any and self.current_filepath and \
             os.path.basename(original_filepath_if_any).lower() == os.path.basename(self.current_filepath).lower())):
            
            # If episode-specific runtime was found, player duration might still be more accurate for *that specific file*.
            # If no episode-specific runtime, player duration is definitely better than show average.
            if duration_seconds_to_cache is None or abs(duration_seconds_to_cache - self.total_duration_seconds) > 120: # If player duration is significantly different (e.g. > 2 mins)
                logger.info(f"Using player-provided duration ({self.total_duration_seconds}s) for caching '{display_name}' (overriding API/episode runtime: {duration_seconds_to_cache}s).")
                duration_seconds_to_cache = self.total_duration_seconds
            else:
                 logger.info(f"Player-provided duration ({self.total_duration_seconds}s) is close to API/episode runtime ({duration_seconds_to_cache}s). Using API/episode for cache consistency.")
        
        if duration_seconds_to_cache is not None:
            new_data_to_cache["duration_seconds"] = duration_seconds_to_cache

        # --- Simkl ID based consolidation and merging ---
        existing_key_for_id, existing_info = self.media_cache.get_by_simkl_id(simkl_id)

        if existing_info: # An entry with this simkl_id already exists
            logger.info(f"Simkl ID {simkl_id} ('{display_name or existing_info.get('movie_name')}') already cached under key '{existing_key_for_id}'. Merging new data.")
            
            merged_data = {**existing_info} # Start with existing data

            # Smart merge: new data takes precedence if not None, or if existing is None/empty
            for key, new_value in new_data_to_cache.items():
                if new_value is not None: # Only consider new values that are not None
                    if key not in merged_data or merged_data[key] is None or str(merged_data[key]).strip() == "":
                        merged_data[key] = new_value
                    elif isinstance(new_value, dict) and isinstance(merged_data.get(key), dict):
                        # For dicts (like 'ids' or '_api_full_details'), merge them deeply if appropriate
                        if key == 'ids': # Simple overwrite for 'ids' is fine, new_data_to_cache['ids'] is already complete
                             merged_data[key] = new_value
                        elif key == '_api_full_details': # Prefer newer full details
                             merged_data[key] = new_value
                        else: # Generic dict merge (could be refined)
                             merged_data[key] = {**merged_data.get(key, {}), **new_value}
                    elif key == 'source': # Always update source to reflect the latest update
                        merged_data[key] = new_value
                    elif key == 'overview' and not merged_data.get('overview') and new_value: # Fill overview if missing
                        merged_data[key] = new_value
                    elif key == 'poster_url' and not merged_data.get('poster_url') and new_value: # Fill poster if missing
                        merged_data[key] = new_value
                    else: # General overwrite for other fields if new_value is present
                        merged_data[key] = new_value

            if is_generic_episode_title(merged_data.get("episode_title")):
                if new_data_to_cache.get("episode_title") and not is_generic_episode_title(new_data_to_cache["episode_title"]):
                    merged_data["episode_title"] = new_data_to_cache["episode_title"]
                else:
                    merged_data.pop("episode_title", None)
            
            # Ensure essential fields are correctly set from the latest information
            if display_name: merged_data["movie_name"] = display_name
            if media_type: merged_data["type"] = media_type
            merged_data["simkl_id"] = simkl_id # Ensure it's the correct int type

            self.media_cache.update(existing_key_for_id, merged_data)
            logger.info(f"Updated entry for Simkl ID {simkl_id} at key '{existing_key_for_id}'.")
            
            # If the current call was with a different key (cache_key_to_use)
            # and that key points to a now-redundant entry (that isn't the one we just updated), remove it.
            if cache_key_to_use != existing_key_for_id:
                other_entry_at_cache_key = self.media_cache.get(cache_key_to_use)
                if other_entry_at_cache_key:
                    # If the other entry has the same simkl_id, or no simkl_id (temp entry), it's redundant
                    if other_entry_at_cache_key.get("simkl_id") == simkl_id or not other_entry_at_cache_key.get("simkl_id"):
                        logger.info(f"Removing redundant cache entry at '{cache_key_to_use}' after merging into '{existing_key_for_id}'.")
                        self.media_cache.remove(cache_key_to_use)
        else: # No existing entry for this simkl_id, create a new one
            # Ensure all essential fields are present before setting
            if "movie_name" not in new_data_to_cache and display_name: new_data_to_cache["movie_name"] = display_name
            if "type" not in new_data_to_cache and media_type: new_data_to_cache["type"] = media_type
            if "simkl_id" not in new_data_to_cache: new_data_to_cache["simkl_id"] = simkl_id
            if "source" not in new_data_to_cache: new_data_to_cache["source"] = source_description or "initial_cache_media_info"

            self.media_cache.set(cache_key_to_use, new_data_to_cache)
            logger.info(f"Cached new info for '{new_data_to_cache.get('movie_name', 'N/A')}' (ID: {simkl_id}) under key '{cache_key_to_use}'.")

        # If currently tracking this item, update instance state
        if self.currently_tracking and \
           (cache_key_to_use == self.currently_tracking.lower() or \
            (original_filepath_if_any and self.current_filepath and os.path.basename(original_filepath_if_any).lower() == os.path.basename(self.current_filepath).lower())):
            
            is_new_id_for_instance = (self.simkl_id != simkl_id)
            
            self.simkl_id = simkl_id
            if display_name: self.movie_name = display_name
            if media_type: self.media_type = media_type
            if season is not None: self.season = season
            if episode is not None: self.episode = episode
            if season_display is not None: self.display_season = season_display
            if episode_display is not None: self.display_episode = episode_display
            if episode_title_for_cache and not is_generic_episode_title(episode_title_for_cache):
                self.episode_title = episode_title_for_cache
            elif getattr(self, "_local_episode_title", None):
                self.episode_title = self._local_episode_title
            else:
                self.episode_title = None
            if poster_url_for_cache:
                if str(poster_url_for_cache).startswith("http://") or str(poster_url_for_cache).startswith("https://"):
                    self.poster_url = str(poster_url_for_cache)
                else:
                    self.poster_url = f"https://simkl.net/posters/{poster_url_for_cache}_m.jpg"
            if year is not None:
                try:
                    self.year = int(year)
                except (ValueError, TypeError):
                    pass

            self._derive_display_season_episode()
            
            current_total_duration = new_data_to_cache.get("duration_seconds")
            if current_total_duration is not None and \
               (self.total_duration_seconds is None or abs(self.total_duration_seconds - current_total_duration) > 2): # Allow small variance
                self.total_duration_seconds = current_total_duration
                self.estimated_duration = current_total_duration # Update estimate
                logger.info(f"Instance duration updated to {current_total_duration}s for '{self.movie_name}'.")            
            
            # Notify if ID or official title changes
            if is_new_id_for_instance or (display_name and self.movie_name != display_name):
                notify_text = f"Playing: '{self.movie_name}'"
                if self.media_type in ['show', 'anime']:
                    suffix = self._build_episode_display_suffix()
                    if suffix:
                        notify_text += suffix
                elif year is not None: notify_text += f" ({year})" # Use year from params if available
                elif new_data_to_cache.get('year') is not None: notify_text += f" ({new_data_to_cache.get('year')})"

                media_label = (self.media_type or 'media').capitalize()
                self._send_notification(f"{media_label} Identified", notify_text, online_only=True)


    def is_complete(self, threshold_override=None):
        """Checks if the currently tracked media has met the completion threshold."""
        if not self.currently_tracking: return False
        if self.completed: return True # Already marked

        threshold_to_use = threshold_override if threshold_override is not None else self.completion_threshold

        # Prefer position-based percentage if available and reliable
        percentage = self._calculate_percentage(use_position=True)
        if percentage is None: # Fallback to accumulated watch time
            percentage = self._calculate_percentage(use_accumulated=True)

        if percentage is None or threshold_to_use is None:
            return False # Cannot determine completion

        is_now_complete = float(percentage) >= float(threshold_to_use)
        
        # Log first time completion detection for this item
        if is_now_complete and not hasattr(self, '_logged_completion_for_this_item'):
            media_desc = f"{self.media_type or 'media'}"
            if self.media_type in ['show', 'anime']:
                if self.season is not None and self.episode is not None: media_desc += f" S{self.season}E{self.episode}"
                elif self.episode is not None: media_desc += f" E{self.episode}"
            logger.info(f"Completion threshold ({threshold_to_use}%) met for {media_desc}: '{self.movie_name or self.currently_tracking}' at {percentage:.2f}%.")
            self._logged_completion_for_this_item = True # Prevent re-logging for this item
        
        return is_now_complete    
    def _store_guessit_fallback_data(self, filepath, guessit_info, cache_key_override=None, retry_attempt=1):
        """Stores fallback data from guessit when Simkl API identification fails or is unavailable with retry mechanism."""
        max_retries = 3
        
        if not guessit:
            logger.debug("Guessit not available, cannot store fallback data.")
            return
        if not guessit_info or not isinstance(guessit_info, dict):
            logger.debug("No valid guessit data to store as fallback.")
            return

        try:
            raw_title_from_guessit = guessit_info.get('title')
            year_from_guessit = guessit_info.get('year', 0)
            media_type_from_guessit = guessit_info.get('type', 'episode') # 'episode' or 'movie'
            season_from_guessit = guessit_info.get('season')
            episode_from_guessit = guessit_info.get('episode')
            is_episode_guess = (
                media_type_from_guessit == 'episode'
                and season_from_guessit is not None
                and episode_from_guessit is not None
            )
            
            # Check for invalid detection and retry if needed
            if not raw_title_from_guessit or raw_title_from_guessit == '?' or (year_from_guessit == 0 and not is_episode_guess):
                if retry_attempt <= max_retries:
                    logger.warning(f"Invalid guessit fallback data for file '{filepath}' (attempt {retry_attempt}/{max_retries}): title='{raw_title_from_guessit}', year={year_from_guessit}. Retrying...")
                    # Wait a moment and retry with fresh parsing
                    time.sleep(1)
                    try:
                        new_guessit_info = guessit.guessit(os.path.basename(filepath))
                        return self._store_guessit_fallback_data(filepath, new_guessit_info, cache_key_override, retry_attempt + 1)
                    except Exception as e:
                        logger.error(f"Error during guessit fallback retry: {e}")
                        return
                else:
                    logger.error(f"Failed to get valid guessit fallback data after {max_retries} attempts for file '{filepath}'. Skipping.")
                    self._send_notification("Guessit Fallback Failed", f" File skipped. Could not extract fallback data for '{os.path.basename(filepath)}' after {max_retries} attempts.")
                    return

            year_from_guessit = guessit_info.get('year') or self._year_from_path_context(filepath)

            # Use provided cache_key or derive from filepath/title
            cache_key_to_use = cache_key_override
            if not cache_key_to_use:
                 cache_key_to_use = os.path.basename(filepath).lower() if filepath else raw_title_from_guessit.lower()
            
            fallback_data = {
                "movie_name": raw_title_from_guessit, # Store as movie_name for consistency
                "type": media_type_from_guessit, # This is guessit's type
                "season": season_from_guessit,
                "episode": episode_from_guessit,
                "year": year_from_guessit,
                "source": "guessit_fallback_stored",
                "original_filepath": filepath # Crucial for later re-identification attempts
            }

            logger.info(f"Storing guessit fallback for '{raw_title_from_guessit}' (Key: {cache_key_to_use}): "
                        f"Type='{media_type_from_guessit}', S={season_from_guessit}, E={episode_from_guessit}")
            self.media_cache.set(cache_key_to_use, fallback_data)

            # If currently tracking this item and it's still unidentified by Simkl, apply guessit info to state
            if self.currently_tracking and not self.simkl_id and \
               ( (filepath and os.path.basename(filepath).lower() == self.currently_tracking.lower()) or \
                 raw_title_from_guessit.lower() == self.currently_tracking.lower() ):
                
                self.movie_name = raw_title_from_guessit # Use guessit title as current official title
                self.media_type = media_type_from_guessit # Use guessit type as current type
                self.season = season_from_guessit
                self.episode = episode_from_guessit
                # Simkl ID remains None
                logger.info("Applied guessit fallback data to current tracking state.")
        except Exception as e:
            logger.error(f"Error storing guessit fallback data: {e}", exc_info=True)

    def _fetch_and_update_cache_with_full_details(self, simkl_id, media_type, original_input_key, resolved_title_hint):
        """Fetches full details for a media item and updates the cache via cache_media_info."""
        if not self.client_id or not self.access_token:
            logger.info(f"[CacheEnhance] Skipping detail fetch for {simkl_id}: no Simkl credentials.")
            return
        if not is_internet_connected():
            logger.info(f"[CacheEnhance] Skipping detail fetch for {simkl_id}: no internet connection.")
            return

        logger.info(f"[CacheEnhance] Attempting to fetch full details for {media_type} ID {simkl_id} ('{resolved_title_hint}') to enhance cache.")
        
        details = None
        try:
            if media_type == 'movie':
                details = get_movie_details(simkl_id, self.client_id, self.access_token)
            elif media_type in ['show', 'anime']:
                details = get_show_details(simkl_id, self.client_id, self.access_token)
            else:
                logger.warning(f"[CacheEnhance] Unknown media type '{media_type}' for Simkl ID {simkl_id}. Cannot fetch details.")
                return
        except Exception as e:
            logger.error(f"[CacheEnhance] Error fetching details for {media_type} ID {simkl_id}: {e}", exc_info=True)
            return

        if details:
            overview = details.get('overview')
            # imdb_id is part of 'ids', which cache_media_info handles.
            
            poster_url_from_api = details.get('poster') # This is usually like "ab/cdfg..." or a full path for some endpoints

            logger.info(f"[CacheEnhance] Fetched for ID {simkl_id}: overview ({'yes' if overview else 'no'}), "
                        f"imdb_id (in ids: {'yes' if details.get('ids', {}).get('imdb') else 'no'}), "
                        f"poster_url ({poster_url_from_api or 'no'})")

            # Use existing cache_media_info to update the cache.
            # This method handles finding/updating existing entries by simkl_id or original_input_key.
            # Use existing cache_media_info to update the cache.
            self.cache_media_info(
                original_title_key=original_input_key,
                simkl_id=simkl_id,
                display_name=details.get('title', resolved_title_hint),
                media_type=details.get('type', media_type), # Use API's type if available
                # season and episode are not typically part of get_movie_details/get_show_details for a general item,
                # but if this method were to be used for specific episodes, they'd need to be passed.
                # For now, assume this fetches general movie/show details.
                season=details.get('season'), # If API provides it (unlikely for base show/movie details)
                episode=details.get('episode'), # If API provides it
                year=details.get('year'),
                runtime_minutes=details.get('runtime'),
                api_ids=details.get('ids'),
                overview=overview,
                poster_url=poster_url_from_api,
                source_description="simkl_api_cache_enhance", # Specific source
                original_filepath_if_any=original_input_key if os.path.sep in original_input_key or (os.path.altsep and os.path.altsep in original_input_key) else None, # Pass if original_input_key is a path
                _api_full_details=details
            )
        else:
            logger.warning(f"[CacheEnhance] Failed to fetch full details for {media_type} ID {simkl_id} (details object was None).")
            
    def _get_player_type(self, process_name_lower):
        """Identify player type from process name for notification purposes"""
        # Only identify players that support position/duration data
        if 'vlc' in process_name_lower:
            return "VLC"
        if any(p in process_name_lower for p in ['mpc-hc.exe', 'mpc-hc64.exe', 'mpc-be.exe', 'mpc-be64.exe']):
            return "MPC-HC/BE"
        if 'mpc-qt' in process_name_lower:
            return "MPC-QT"
        if 'mpv' in process_name_lower:
            return "MPV"
        
        # Check for MPV wrappers if not already detected as regular MPV
        if self._mpv_wrapper_integration and self._mpv_wrapper_integration.is_mpv_wrapper(process_name_lower):
            wrapper_exe, wrapper_name, _ = self._mpv_wrapper_integration.get_wrapper_info(process_name_lower)
            if wrapper_name:
                return f"{wrapper_name} (MPV Wrapper)"
            return "MPV Wrapper"
        # Unsupported players: Windows Media Player, QuickTime, and other players
        # that don't support getting position/duration data
        return None
        
    def _get_player_config_instructions(self, player_type):
        """Get configuration instructions for enabling web interface in specific players"""
        if player_type == "VLC":
            return "Enable web interface in VLC: Tools → Preferences → Interface → Main interfaces → Check 'Web'"
        if player_type in ["MPC-HC/BE", "MPC-HC", "MPC-BE"]:
            return "Enable web interface in MPC: View → Options → Player → Web Interface → Check 'Listen on port'"
        if player_type == "MPC-QT":
            return "Enable web interface in MPC-QT: View → Options → Player → Web Interface → Check 'Enable web server'"        
        if player_type == "MPV":
            return "Enable IPC socket in mpv.conf: add 'input-ipc-server=\\.\\pipe\\mpvsocket' line"
        if "MPV Wrapper" in player_type:
            return "Enable IPC socket in mpv.conf of your player. Check documentation for details."
        
        return "Please check if web interface/IPC is enabled in your player settings."

    def close(self):
        """Clean up resources on application shutdown."""
        if hasattr(self, "discord_rpc") and self.discord_rpc:
            try:
                self.discord_rpc.close()
            except Exception:
                pass
