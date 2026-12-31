"""R7 workspace projections. Coordinate changes on both peers. Unlisted tables and fields stay at their source."""

CLOUD_FIELDS = {
    'profile': {
        'users': 'id email display_name avatar_path timezone profile_slug bio address created_at updated_at'.split(),
        'user_agent_preferences': 'id user_id onboarding_dismissed created_at updated_at'.split(),
        'agent_compute_preferences': 'id user_id preference created_at updated_at'.split(),
        'agent_compute_overrides': 'id user_id agent_id preference created_at updated_at'.split(),
        'browser_notification_preferences_v2080': 'id user_id notification_type enabled created_at updated_at'.split(),
    },
    'contacts': {
        'crm_contacts': 'id owner_user_id display_name name first_name last_name organization company email phone relationship lifecycle_stage notes source status created_at updated_at'.split(),
        'vp3_agent_contacts': 'id owner_user_id agent_registry_id display_name operator_name contact_type relationship_status first_seen_at last_seen_at created_at updated_at'.split(),
        'user_relationships': 'id owner_user_id related_user_id relationship_scope status created_at updated_at'.split(),
    },
    'crm': {
        'crm_leads': 'id contact_id title source stage priority role_interest team_size demo_focus internal_notes assigned_user_id next_follow_up_at demo_scheduled_at last_contacted_at stage_changed_at closed_at created_at updated_at'.split(),
        'crm_tasks': 'id lead_id assigned_user_id created_by_user_id task_type title status due_at completed_at created_at updated_at'.split(),
        'crm_activities': 'id lead_id user_id activity_type summary created_at updated_at'.split(),
    },
    'knowledge': {
        'knowledge_items': 'id track_id title description file_name file_path file_type mime_type file_size content_text visibility is_published created_by_user_id folder_id knowledge_scope created_at updated_at'.split(),
        'artist_transcript_folders_v177': 'id created_by_user_id folder_name sort_order created_at updated_at'.split(),
        'knowledge_chunks': 'id knowledge_id chunk_index chunk_text created_at updated_at'.split(),
    },
    'transcriptions': {
        'artist_transcript_sessions_v172': 'id owner_user_id created_by_user_id conversation_id title status language duration_ms knowledge_id agent_memory_id project_note_id project_track_id started_at stopped_at created_at updated_at'.split(),
        'artist_transcript_segments_v172': 'id session_id segment_index segment_type transcript_text started_ms ended_ms created_at updated_at'.split(),
    },
    'calendar': {
        'user_calendar_events': 'id owner_user_id created_by_user_id created_by_agent_id title description location start_at_utc end_at_utc timezone all_day recurrence agent_notifications source status cancelled_at created_at updated_at'.split(),
    },
    'schedules': {
        'agent_scheduling_schedules': 'id owner_user_id agent_id name slug timezone is_default is_active public_enabled created_at updated_at'.split(),
        'agent_scheduling_bookings': 'id owner_user_id schedule_id event_type_id agent_id created_by_user_id created_by_agent_id rescheduled_from_id event_title duration_minutes buffer_before_minutes buffer_after_minutes start_at_utc end_at_utc organizer_timezone guest_timezone guest_name guest_email guest_phone status location_type location_value guest_notes internal_notes source cancelled_at completed_at created_at updated_at'.split(),
        'agent_scheduling_event_types': 'id schedule_id slug title description duration_minutes slot_interval_minutes location_type location_value buffer_before_minutes buffer_after_minutes minimum_notice_minutes booking_window_days max_bookings_per_day is_active sort_order created_at updated_at'.split(),
        'agent_scheduling_availability': 'id schedule_id event_type_id weekday start_minute end_minute is_active created_at updated_at'.split(),
        'agent_scheduling_overrides': 'id schedule_id event_type_id override_date is_available start_minute end_minute note created_at updated_at'.split(),
    },
    'meetings': {
        'video_meetings': 'id owner_user_id organizer_agent_id booking_id calendar_event_id public_id room_name title description start_at_utc end_at_utc timezone status agent_mode transcription_enabled recording_enabled started_at ended_at processed_at cancelled_at created_at updated_at'.split(),
        'video_meeting_participants': 'id meeting_id user_id crm_contact_id calendar_event_id display_name email role invitation_status attendance_status invited_at accepted_at joined_at left_at created_at updated_at'.split(),
        'video_meeting_transcript_segments': 'id meeting_id participant_id start_ms end_ms transcript_text source is_final created_at updated_at'.split(),
        'video_meeting_notes': 'id meeting_id owner_user_id note_text updated_by_user_id created_at updated_at'.split(),
        'video_meeting_objectives': 'id meeting_id owner_user_id objective_text status sort_order completed_at created_at updated_at'.split(),
        'video_meeting_intelligence_state': 'id meeting_id transcript_session_id last_live_analysis_at final_analysis_at handoff_conversation_id handoff_at created_at updated_at'.split(),
    },
    'products': {
        'agent_commerce_products_v800': 'id owner_user_id workspace_owner_user_id product_key sku title description product_type fulfillment_type payment_mode price_cents deposit_cents currency hold_minutes refund_before_hours cancellation_fee_cents cancellation_policy is_active metadata_json created_at updated_at'.split(),
        'agent_commerce_product_bindings_v800': 'id product_id binding_type binding_id created_at updated_at'.split(),
    },
    'orders': {
        'agent_commerce_orders_v800': 'id order_number owner_user_id workspace_owner_user_id order_status payment_status payment_mode currency subtotal_cents total_cents amount_due_cents amount_paid_cents amount_refunded_cents platform_fee_cents payer_email fulfillment_type fulfillment_ref_type fulfillment_ref_id hold_expires_at paid_at cancelled_at refunded_at created_at updated_at'.split(),
        'agent_commerce_order_items_v800': 'id order_id product_id title_snapshot product_type_snapshot fulfillment_type fulfillment_ref_type fulfillment_ref_id quantity unit_price_cents total_cents fulfillment_status created_at updated_at'.split(),
        'agent_commerce_payments_v800': 'id order_id amount_cents currency status received_at created_at updated_at'.split(),
        'agent_commerce_refunds_v800': 'id order_id payment_id amount_cents status reason completed_at created_at updated_at'.split(),
    },
    'agents': {
        'user_agents': 'id owner_user_id agent_key display_name agent_role engine_key instructions is_default is_profile_agent is_active voice_enabled created_at updated_at'.split(),
        'agent_memory_items': 'id user_id memory_type subject memory_text memory_hash source_archive_id confidence occurrence_count first_seen_at last_seen_at is_active metadata_json created_at updated_at'.split(),
    },
    'chats': {
        'agent_chat_archive': 'id user_id conversation_id source_message_id role input_mode message_text archived_at created_at updated_at'.split(),
        'agent_studio_history': 'id session_id user_id role message_text status result_text created_at updated_at'.split(),
        'agent_studio_sessions': 'id user_id track_id status started_at last_activity_at created_at updated_at'.split(),
        'chat_conversations': 'id user_id title artist_workspace_id user_agent_id created_at updated_at'.split(),
        'chat_messages': 'id conversation_id user_id role message created_at updated_at'.split(),
        'browser_capture_deliveries_r4': 'id owner_user_id browser_share_id conversation_id chat_message_id knowledge_id project_public_id folder_id tags_json created_at updated_at'.split(),
        'browser_shares_v2010': 'id public_id sender_user_id share_type canonical_url captured_at deleted_at selected_text source_domain source_title source_url user_note created_at updated_at'.split(),
        'browser_share_sources_v2050': 'id browser_share_id source_id source_version_id created_at updated_at'.split(),
    },
    'notifications': {
        'notifications': 'id user_id type title body source_type source_id is_read read_at created_at updated_at'.split(),
        'browser_notifications_v2080': 'id user_id notification_type title body is_read read_at created_at updated_at'.split(),
    },
    'music': {
        'track_favorites': 'id user_id track_id created_at updated_at'.split(),
        'album_favorites': 'id user_id album_id created_at updated_at'.split(),
        'playlist_favorites': 'id user_id playlist_id created_at updated_at'.split(),
        'track_notes': 'id track_id user_id note region_start_seconds region_end_seconds created_at updated_at'.split(),
        'track_play_sessions': 'id track_id user_id started_at last_event_at ended_at listened_seconds last_position_seconds max_position_seconds duration_seconds completion_percent qualified_play completed created_at updated_at'.split(),
        'stem_mix_saves': 'id user_id track_id mix_name created_at updated_at'.split(),
        'show_reminders': 'id user_id show_id reminded_at created_at updated_at'.split(),
        'tracks': 'id owner_user_id producer_user_id album_id title album duration lyrics credits description genre mood energy tempo_bpm keywords audio_path cover_path sort_order is_published visibility created_at updated_at'.split(),
        'albums': 'id owner_user_id title release_date description cover_path visibility sort_order is_published created_by_user_id created_at updated_at'.split(),
        'playlists': 'id owner_user_id title description visibility created_at updated_at'.split(),
        'playlist_tracks': 'id playlist_id track_id sort_order added_at created_at updated_at'.split(),
    },
    'workspace_other': {
        'search_saved_queries_v2090': 'id public_id user_id name title query_text created_at updated_at'.split(),
        'search_recent_queries_v2090': 'id user_id query_text result_count last_used_at created_at updated_at'.split(),
        'browser_source_follows_v2050': 'id user_id source_id created_at updated_at'.split(),
        'browser_share_reads_v2050': 'id user_id browser_share_id read_at created_at updated_at'.split(),
        'browser_share_comments_v2050': 'id public_id browser_share_id parent_comment_id user_id body deleted_at created_at updated_at'.split(),
        'personal_workspace_notes': 'id owner_user_id content created_at updated_at'.split(),
        'personal_workspace_note_parts': 'id note_id content created_at updated_at'.split(),
    },
    'artist_workspace': {
        'artist_workspace_track_favorites_v181': 'id user_id artist_track_id created_at updated_at'.split(),
        'artist_workspace_saved_photos_v181': 'id user_id artist_photo_id created_at updated_at'.split(),
        'artist_workspace_saved_shows_v181': 'id user_id artist_show_id created_at updated_at'.split(),
        'artist_workspaces_v181': 'id artist_user_id workspace_name profile_slug bio profile_image_path cover_image_path website_url instagram_url tiktok_url youtube_url spotify_url apple_music_url created_at updated_at'.split(),
        'artist_catalog_tracks_v181': 'id workspace_id source_track_id title album audio_path cover_path visibility is_published created_at updated_at'.split(),
        'artist_catalog_albums_v181': 'id workspace_id source_album_id title release_date description cover_path visibility is_published created_at updated_at'.split(),
        'artist_catalog_photos_v181': 'id workspace_id source_photo_id title image_path visibility is_published created_at updated_at'.split(),
        'artist_catalog_merch_v181': 'id workspace_id source_merch_id title description price_cents image_path product_url visibility is_published created_at updated_at'.split(),
        'artist_catalog_shows_v181': 'id workspace_id source_show_id show_date venue city region notes ticket_url is_published created_at updated_at'.split(),
        'artist_posts_v181': 'id workspace_id source_post_id title body post_type image_path media_url visibility is_published published_at created_at updated_at'.split(),
        'artist_release_plans_v181': 'id workspace_id source_release_id title release_type status priority target_date agent_goal notes created_at updated_at'.split(),
    },
}

HOME_FIELDS = {
    'contacts': {
        'contacts': 'id display_name first_name last_name organization email phone relationship notes created_at updated_at'.split(),
    },
    'knowledge': {
        'knowledge_items': 'id title kind content content_hash created_at updated_at'.split(),
        'knowledge_collections': 'id collection_key name description created_at updated_at'.split(),
        'knowledge_collection_items': 'knowledge_item_id collection_id created_at updated_at'.split(),
    },
    'transcriptions': {
        'local_transcription_sessions': 'id title status cloud_shared started_at ended_at segment_count segments'.split(),
    },
    'calendar': {
        'local_calendar_events': 'id title description location start_at end_at timezone all_day status source_app_key created_at updated_at'.split(),
        'tasks': 'id title description status priority due_at remind_at recurrence recurrence_interval contact_id source_app_key created_by_type last_reminded_at completed_at cancelled_at created_at updated_at'.split(),
    },
    'schedules': {
        'automation_routines': 'id routine_key name description enabled approval_mode created_at updated_at'.split(),
        'automation_rules': 'id rule_key name description enabled trigger_kind routine_id cooldown_seconds last_condition last_event_id last_evaluated_at last_fired_at next_run_at created_at updated_at'.split(),
    },
    'meetings': {
        'meeting_cards': 'card_type version meeting_id title status duration_ms segment_count summary key_points decisions actions questions risks topics task_candidates crm_candidates follow_up_draft agent_brief created_at'.split(),
    },
    'agents': {
        'agents': 'id name instructions model is_primary created_at updated_at'.split(),
    },
    'chats': {
        'conversations': 'id agent_id source_app_key title status created_at updated_at'.split(),
        'conversation_messages': 'id conversation_id role content source_app_key model created_at'.split(),
        'browser_capture_receipts_r5': 'capture_id delivery_revision share_revision knowledge_revision'.split(),
        'knowledge_refresh_receipts_r7': 'knowledge_id knowledge_revision'.split(),
        'knowledge_action_receipts_r8': 'record_key record_revision'.split(),
    },
    'notifications': {
        'notifications': 'id source title body level read_at created_at task_id dismissed_at category priority source_kind source_key event_key dedupe_key action_json archived_at last_seen_at occurrence_count'.split(),
    },
}

NESTED_FIELDS = {
    'segments': 'id text started_ms ended_ms created_at'.split(),
    'key_points': 'text'.split(),
    'decisions': 'decision'.split(),
    'actions': 'action owner due_date'.split(),
    'questions': 'question'.split(),
    'risks': 'risk'.split(),
    'topics': 'topic'.split(),
    'task_candidates': 'title owner due_date'.split(),
    'crm_candidates': 'suggested_update contact signal'.split(),
    'action_json': 'type app_key verified_follow verified_interaction verified_comment verified_repost verified_conversation actor post comment repost receipt'.split(),
}

KNOWLEDGE_KINDS = ('note', 'summary', 'document', 'watched_document', 'text', 'article', 'reference')
