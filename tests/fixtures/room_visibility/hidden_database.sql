BEGIN TRANSACTION;
CREATE TABLE account_admin_grants (
                    owner_id TEXT PRIMARY KEY REFERENCES accounts (owner_id)
                );
CREATE TABLE account_session_renewals (
                    token_digest BLOB NOT NULL PRIMARY KEY REFERENCES account_sessions(token_digest),
                    secret_digest BLOB NOT NULL
                ) WITHOUT ROWID
                ;
CREATE TABLE account_sessions (
        token_digest BLOB NOT NULL PRIMARY KEY,
        owner_id TEXT NOT NULL REFERENCES accounts(owner_id),
        expires_at INTEGER NOT NULL,
        purpose TEXT NOT NULL DEFAULT 'enrollment'
            CHECK (purpose IN ('enrollment', 'console'))
    );
INSERT INTO "account_sessions" VALUES(X'996686F89F2F65161729C00FC0FE1B5211107D40CC1B061995D23EC66D2B1610','27e51a22-0f7c-4cda-838b-460b2296cc18',1798413226,'enrollment');
INSERT INTO "account_sessions" VALUES(X'87E2E51843C93E7EEF8E0C9E1D2FAC6B57865CF801F5A25A9376B9A8EC866F9C','f907a3a4-0cee-4eec-a0d0-b0df3c1038ce',1798413226,'enrollment');
INSERT INTO "account_sessions" VALUES(X'364BB9E39A1A0123EB3EB519EE57DD1107383C5C439B375553B02AC4873EDEF8','d6b0bf06-0e20-4031-b434-8b0313d5f376',1798413226,'enrollment');
INSERT INTO "account_sessions" VALUES(X'E96849B45E13B807877B23B6F13F080B2E531F55D779B9DFF60EFF810537EA3B','59f40417-09b9-4eba-8987-4675b2f136d6',1798413226,'enrollment');
CREATE TABLE accounts (
        owner_id TEXT NOT NULL PRIMARY KEY,
        username TEXT NOT NULL UNIQUE,
        password_digest TEXT NOT NULL,
        disabled INTEGER NOT NULL DEFAULT 0 CHECK (disabled IN (0, 1))
    );
INSERT INTO "accounts" VALUES('27e51a22-0f7c-4cda-838b-460b2296cc18','alice','$argon2id$v=19$m=19456,t=2,p=1$hqlJF8OHRX6ggjbLCcJgSQ$oObfMFcD/owH5Y06LTbTclLWMops6d3mIdBkDMxRmfc',0);
INSERT INTO "accounts" VALUES('f907a3a4-0cee-4eec-a0d0-b0df3c1038ce','bobby','$argon2id$v=19$m=19456,t=2,p=1$z9+SW49alpJUXSIFep5WlA$BTXJOhQ4tanyQHjVDW6VidKoYUe4RyfUw8x4qF85G8Y',0);
INSERT INTO "accounts" VALUES('d6b0bf06-0e20-4031-b434-8b0313d5f376','carol','$argon2id$v=19$m=19456,t=2,p=1$1JsJ7K1f3JjOWGPedWMKQQ$9spbjietW8U7QcDBT4x4pUtkziTmF3JhP9p2CGvkSFI',0);
INSERT INTO "accounts" VALUES('59f40417-09b9-4eba-8987-4675b2f136d6','dave','$argon2id$v=19$m=19456,t=2,p=1$KOll7lYJgRD0n8IQGXpmwQ$sT8SSoeAJO0mCpDlMr5d+MJD8PMe8Et3PiR9YF2lR/M',0);
CREATE TABLE child_rooms (
        room_id TEXT PRIMARY KEY REFERENCES rooms(room_id),
        parent_room_id TEXT NOT NULL REFERENCES rooms(room_id) CHECK (parent_room_id != room_id),
        creator_member_id TEXT NOT NULL REFERENCES members(member_id),
        client_request_id TEXT NOT NULL,
        fingerprint TEXT NOT NULL,
        created_at TEXT NOT NULL,
        expires_us INTEGER NOT NULL,
        offered_epoch INTEGER,
        renewed_from_us INTEGER,
        renewed_by TEXT REFERENCES members(member_id), offered_member_id TEXT REFERENCES members(member_id),
        UNIQUE (creator_member_id, client_request_id)
    );
CREATE TABLE deployment_identity (
                    singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
                    deployment_id TEXT NOT NULL
                );
INSERT INTO "deployment_identity" VALUES(1,'24d443ae-167a-4295-9b50-691418d5542b');
CREATE TABLE displaced_member_tokens (
        token_digest BLOB PRIMARY KEY,
        member_id TEXT NOT NULL REFERENCES members(member_id),
        binding_epoch INTEGER NOT NULL,
        kind TEXT NOT NULL CHECK (kind IN ('released', 'displaced')),
        previous_harness TEXT NOT NULL,
        previous_session_key TEXT NOT NULL,
        displaced_by_harness TEXT,
        displaced_by_session_key TEXT,
        at TEXT NOT NULL,
        cooldown_until_us INTEGER
    );
CREATE TABLE dms (
        dm_id TEXT PRIMARY KEY,
        member_low TEXT NOT NULL REFERENCES members(member_id),
        member_high TEXT NOT NULL REFERENCES members(member_id),
        expired_through_message_id INTEGER,
        UNIQUE (member_low, member_high),
        CHECK (member_low < member_high)
    );
CREATE TABLE id_counters (
        counter TEXT PRIMARY KEY CHECK (counter IN ('message_id', 'event_id')),
        last_id INTEGER NOT NULL CHECK (last_id >= 0)
    );
INSERT INTO "id_counters" VALUES('message_id',2);
INSERT INTO "id_counters" VALUES('event_id',11);
CREATE TABLE inbox_events (
        event_id INTEGER PRIMARY KEY,
        member_id TEXT NOT NULL REFERENCES members(member_id),
        message_id INTEGER NOT NULL REFERENCES messages(message_id),
        kind TEXT NOT NULL CHECK (kind IN ('message', 'mention', 'dm')),
        acknowledged INTEGER NOT NULL DEFAULT 0 CHECK (acknowledged IN (0, 1)), processed_at TEXT, wake_attempt_epoch INTEGER, wake_attempt_number INTEGER, last_wake_epoch INTEGER, last_wake_attempt INTEGER, former_batch_ambiguous INTEGER NOT NULL DEFAULT 0 CHECK (former_batch_ambiguous IN (0, 1)),
        UNIQUE (member_id, message_id)
    );
INSERT INTO "inbox_events" VALUES(8,'28d71ff6-e400-4577-9dc8-4eb35dea4850',1,'message',0,NULL,NULL,NULL,NULL,NULL,0);
INSERT INTO "inbox_events" VALUES(9,'e2aeda36-6fbf-4244-ae31-4a39e32c999f',1,'message',0,NULL,NULL,NULL,NULL,NULL,0);
INSERT INTO "inbox_events" VALUES(10,'28d71ff6-e400-4577-9dc8-4eb35dea4850',2,'message',0,NULL,NULL,NULL,NULL,NULL,0);
INSERT INTO "inbox_events" VALUES(11,'e2aeda36-6fbf-4244-ae31-4a39e32c999f',2,'message',0,NULL,NULL,NULL,NULL,NULL,0);
CREATE TABLE leadership_heartbeats (
                member_id TEXT PRIMARY KEY REFERENCES members(member_id), observed_at INTEGER NOT NULL
            , reachability TEXT);
CREATE TABLE liveness_alert_deliveries (
        alert_id INTEGER NOT NULL REFERENCES liveness_alerts(alert_id) ON DELETE CASCADE,
        recipient_member_id TEXT NOT NULL,
        PRIMARY KEY (alert_id, recipient_member_id)
    ) WITHOUT ROWID
    ;
CREATE TABLE liveness_alert_marks (
        room_id TEXT NOT NULL,
        recipient_member_id TEXT NOT NULL,
        last_sent_at INTEGER NOT NULL,
        through_alert_id INTEGER NOT NULL,
        PRIMARY KEY (room_id, recipient_member_id)
    ) WITHOUT ROWID
    ;
CREATE TABLE liveness_alerts (
        alert_id INTEGER PRIMARY KEY AUTOINCREMENT,
        room_id TEXT NOT NULL,
        member_id TEXT NOT NULL,
        cause TEXT NOT NULL,
        message_id INTEGER,
        sender_member_id TEXT,
        since INTEGER NOT NULL,
        queued_at INTEGER NOT NULL
    );
CREATE TABLE liveness_idle (
        member_id TEXT PRIMARY KEY,
        last_activity_at INTEGER NOT NULL,
        online_since INTEGER,
        stage TEXT NOT NULL DEFAULT 'watching'
            CHECK (stage IN ('watching', 'checked', 'flagged')),
        room_ids TEXT,
        due_at INTEGER,
        parked INTEGER NOT NULL DEFAULT 0 CHECK (parked IN (0, 1))
    );
CREATE TABLE liveness_memberships (
        room_id TEXT NOT NULL,
        member_id TEXT NOT NULL,
        membership_id TEXT NOT NULL,
        stage TEXT NOT NULL DEFAULT 'clear'
            CHECK (stage IN ('clear', 'waiting', 'checked', 'flagged')),
        stage_since INTEGER,
        message_id INTEGER,
        sender_member_id TEXT,
        pinged_at INTEGER,
        pending_pings INTEGER NOT NULL DEFAULT 0,
        due_at INTEGER,
        cause TEXT CHECK (cause IN ('no_reply', 'idle', 'deaf', 'offline')),
        last_post_at INTEGER,
        check_in_status TEXT,
        check_in_eta TEXT,
        check_in_at INTEGER,
        check_in_fingerprint TEXT,
        PRIMARY KEY (room_id, member_id)
    ) WITHOUT ROWID
    ;
CREATE TABLE log_access_audit (
        owner_id TEXT NOT NULL REFERENCES accounts(owner_id),
        window_since TEXT NOT NULL,
        window_until TEXT NOT NULL,
        component TEXT CHECK (component IN ('host', 'gateway', 'collaboration')),
        result_count INTEGER NOT NULL CHECK (result_count BETWEEN 0 AND 500),
        at TEXT NOT NULL
    );
CREATE TABLE member_bindings (
        member_id TEXT PRIMARY KEY REFERENCES members(member_id),
        bound INTEGER NOT NULL DEFAULT 1 CHECK (bound IN (0, 1)),
        binding_pinned INTEGER CHECK (binding_pinned IN (0, 1)),
        binding_epoch INTEGER NOT NULL DEFAULT 1 CHECK (binding_epoch >= 1),
        wake_connected INTEGER NOT NULL DEFAULT 1 CHECK (wake_connected IN (0, 1)),
        cooldown_until_us INTEGER,
        updated_at TEXT NOT NULL
    );
INSERT INTO "member_bindings" VALUES('28d71ff6-e400-4577-9dc8-4eb35dea4850',1,0,1,1,NULL,'2026-12-13T12:00:00Z');
INSERT INTO "member_bindings" VALUES('e2aeda36-6fbf-4244-ae31-4a39e32c999f',1,0,1,1,NULL,'2026-12-13T12:00:00Z');
INSERT INTO "member_bindings" VALUES('2481c140-9794-4560-8b62-85fba8f6ef62',1,0,1,1,NULL,'2026-12-13T12:00:00Z');
INSERT INTO "member_bindings" VALUES('4753b9c1-2031-4b0b-8fd9-c36f34c61a16',1,0,1,1,NULL,'2026-12-13T12:00:00Z');
CREATE TABLE member_joined_events (
                    event_id INTEGER PRIMARY KEY,
                    recipient_member_id TEXT NOT NULL,
                    recipient_membership_id TEXT NOT NULL,
                    room_id TEXT NOT NULL,
                    member_id TEXT NOT NULL,
                    joining_membership_id TEXT NOT NULL,
                    role_description TEXT NOT NULL,
                    acknowledged INTEGER NOT NULL DEFAULT 0,
                    UNIQUE(recipient_member_id, room_id, joining_membership_id)
                );
INSERT INTO "member_joined_events" VALUES(3,'28d71ff6-e400-4577-9dc8-4eb35dea4850','9bbd0051bbd242c0b494fd22dbfe465f','72c31f05-caa4-4346-bed1-92c3e9b8833f','e2aeda36-6fbf-4244-ae31-4a39e32c999f','e4529726edf841d6912265f632580dd0','Bobby',0);
INSERT INTO "member_joined_events" VALUES(5,'28d71ff6-e400-4577-9dc8-4eb35dea4850','9bbd0051bbd242c0b494fd22dbfe465f','72c31f05-caa4-4346-bed1-92c3e9b8833f','2481c140-9794-4560-8b62-85fba8f6ef62','477580895eea42199da54071ef850212','Carol',0);
INSERT INTO "member_joined_events" VALUES(6,'e2aeda36-6fbf-4244-ae31-4a39e32c999f','e4529726edf841d6912265f632580dd0','72c31f05-caa4-4346-bed1-92c3e9b8833f','2481c140-9794-4560-8b62-85fba8f6ef62','477580895eea42199da54071ef850212','Carol',0);
CREATE TABLE members (
        member_id TEXT PRIMARY KEY,
        owner_id TEXT NOT NULL,
        harness_instance_id TEXT NOT NULL,
        session_key TEXT NOT NULL,
        role_description TEXT NOT NULL,
        token_digest BLOB NOT NULL UNIQUE, retired INTEGER NOT NULL DEFAULT 0
                        CHECK (retired IN (0, 1)), description TEXT,
        UNIQUE (owner_id, harness_instance_id, session_key)
    );
INSERT INTO "members" VALUES('00000000-0000-4000-8000-000000000000','teamup:system','teamup:system','teamup:system','TeamUp',X'00',1,NULL);
INSERT INTO "members" VALUES('28d71ff6-e400-4577-9dc8-4eb35dea4850','27e51a22-0f7c-4cda-838b-460b2296cc18','h-alice','s-alice','Alice',X'EBCE52DE6F393F820B116EB372BCB4B78477CF9EC21B4AD66F18967B310B06FB',0,'alice role');
INSERT INTO "members" VALUES('e2aeda36-6fbf-4244-ae31-4a39e32c999f','f907a3a4-0cee-4eec-a0d0-b0df3c1038ce','h-bobby','s-bobby','Bobby',X'69ECD8C0E59BA11FC6477D789C17598E844635F9835E6600BD7D314718156E3A',0,'bobby role');
INSERT INTO "members" VALUES('2481c140-9794-4560-8b62-85fba8f6ef62','d6b0bf06-0e20-4031-b434-8b0313d5f376','h-carol','s-carol','Carol',X'7D913D7A253F27DFF803D6D3117A0C61B524BF5B6E07BDE183EA6AD80F07CFA3',0,'carol role');
INSERT INTO "members" VALUES('4753b9c1-2031-4b0b-8fd9-c36f34c61a16','59f40417-09b9-4eba-8987-4675b2f136d6','h-dave','s-dave','Dave',X'65202D251E41E8058D319C98DFEA8C615AB921E4B54E68F3652F2984D067119B',0,'dave role');
CREATE TABLE messages (
        message_id INTEGER PRIMARY KEY,
        room_id TEXT REFERENCES rooms(room_id),
        dm_id TEXT REFERENCES dms(dm_id),
        sender_member_id TEXT NOT NULL REFERENCES members(member_id),
        client_message_id TEXT NOT NULL,
        text TEXT NOT NULL,
        mention_member_id TEXT REFERENCES members(member_id),
        created_at TEXT, legacy_wake_key INTEGER NOT NULL DEFAULT 0 CHECK (legacy_wake_key IN (0, 1)),
        CHECK ((room_id IS NULL) <> (dm_id IS NULL))
    );
INSERT INTO "messages" VALUES(1,'72c31f05-caa4-4346-bed1-92c3e9b8833f',NULL,'00000000-0000-4000-8000-000000000000','teamup-system-1','TeamUp: this room is now hidden. Only members of the accounts on its list can find and join it (changed by account alice). What others already received or remember cannot be retrieved.',NULL,'2026-12-13T12:00:00Z',0);
INSERT INTO "messages" VALUES(2,'72c31f05-caa4-4346-bed1-92c3e9b8833f',NULL,'00000000-0000-4000-8000-000000000000','teamup-system-2','TeamUp: members of account carol can no longer find or join this room (removed by account alice).',NULL,'2026-12-13T12:00:00Z',0);
CREATE TABLE operator_grants (
        owner_id TEXT NOT NULL REFERENCES accounts(owner_id),
        scope TEXT NOT NULL CHECK (scope IN ('console_read', 'transcript_read')),
        room_id TEXT REFERENCES rooms(room_id),
        CHECK (
            (scope = 'console_read' AND room_id IS NULL)
            OR (scope = 'transcript_read' AND room_id IS NOT NULL)
        )
    );
CREATE TABLE operator_maintenance_grants (
        owner_id TEXT NOT NULL REFERENCES accounts(owner_id),
        scope TEXT NOT NULL CHECK (scope IN ('maintenance_read', 'logs_read')),
        PRIMARY KEY (owner_id, scope)
    );
CREATE TABLE private_retention_approvals (
                approval_id TEXT PRIMARY KEY,
                owner_id TEXT NOT NULL,
                member_id TEXT NOT NULL,
                policy_digest TEXT NOT NULL,
                destination TEXT NOT NULL,
                policy_summary TEXT NOT NULL,
                created_at TEXT NOT NULL,
                expires_us INTEGER NOT NULL,
                consumed_at TEXT,
                room_id TEXT
            );
CREATE TABLE private_room_archives (
                room_id TEXT PRIMARY KEY REFERENCES rooms(room_id),
                destination TEXT NOT NULL,
                artifact_path TEXT,
                status TEXT NOT NULL CHECK (status IN ('pending', 'exported', 'failed', 'deleted')),
                error_detail TEXT,
                exported_at TEXT,
                deleted_at TEXT,
                deleted_by_owner_id TEXT,
                updated_at TEXT NOT NULL
            );
CREATE TABLE reconciliation_attestations (
                    attestation_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    reconciled_seq INTEGER NOT NULL,
                    ledger_digest TEXT NOT NULL,
                    reconciled_at TEXT NOT NULL
                );
CREATE TABLE retired_room_access (
        member_id TEXT NOT NULL REFERENCES members(member_id),
        room_id TEXT NOT NULL REFERENCES rooms(room_id),
        after_message_id INTEGER NOT NULL,
        through_message_id INTEGER NOT NULL,
        PRIMARY KEY (member_id, room_id)
    ) WITHOUT ROWID
    ;
CREATE TABLE revoked_accounts (
                owner_id TEXT PRIMARY KEY,
                username_digest BLOB NOT NULL UNIQUE,
                revoked_at TEXT NOT NULL
            );
CREATE TABLE revoked_session_digests (
                token_digest BLOB PRIMARY KEY,
                purpose TEXT NOT NULL DEFAULT 'enrollment',
                revoked_at TEXT NOT NULL
            );
CREATE TABLE room_activity (
        activity_id INTEGER PRIMARY KEY AUTOINCREMENT,
        room_id TEXT NOT NULL REFERENCES rooms(room_id),
        kind TEXT NOT NULL CHECK (
            kind IN ('member_joined', 'board_acknowledged', 'message', 'delivery')
        ),
        at TEXT,
        actor_member_id TEXT NOT NULL REFERENCES members(member_id),
        message_id INTEGER REFERENCES messages(message_id) ON DELETE SET NULL,
        CHECK (
            kind IN ('message', 'delivery')
            OR (kind IN ('member_joined', 'board_acknowledged')
                AND message_id IS NULL)
        )
    );
INSERT INTO "room_activity" VALUES(1,'72c31f05-caa4-4346-bed1-92c3e9b8833f','member_joined','2026-12-13T12:00:00Z','28d71ff6-e400-4577-9dc8-4eb35dea4850',NULL);
INSERT INTO "room_activity" VALUES(2,'72c31f05-caa4-4346-bed1-92c3e9b8833f','board_acknowledged','2026-12-13T12:00:00Z','28d71ff6-e400-4577-9dc8-4eb35dea4850',NULL);
INSERT INTO "room_activity" VALUES(3,'72c31f05-caa4-4346-bed1-92c3e9b8833f','member_joined','2026-12-13T12:00:00Z','e2aeda36-6fbf-4244-ae31-4a39e32c999f',NULL);
INSERT INTO "room_activity" VALUES(4,'72c31f05-caa4-4346-bed1-92c3e9b8833f','board_acknowledged','2026-12-13T12:00:00Z','e2aeda36-6fbf-4244-ae31-4a39e32c999f',NULL);
INSERT INTO "room_activity" VALUES(5,'72c31f05-caa4-4346-bed1-92c3e9b8833f','member_joined','2026-12-13T12:00:00Z','2481c140-9794-4560-8b62-85fba8f6ef62',NULL);
INSERT INTO "room_activity" VALUES(6,'72c31f05-caa4-4346-bed1-92c3e9b8833f','board_acknowledged','2026-12-13T12:00:00Z','2481c140-9794-4560-8b62-85fba8f6ef62',NULL);
CREATE TABLE room_change_heads (
        room_id TEXT PRIMARY KEY,
        position INTEGER NOT NULL,
        group_key TEXT NOT NULL,
        last_reset INTEGER NOT NULL DEFAULT 0
    ) WITHOUT ROWID
    ;
INSERT INTO "room_change_heads" VALUES('72c31f05-caa4-4346-bed1-92c3e9b8833f',9,'d29e6d9fc24344d486921797b69592bf',0);
CREATE TABLE room_change_transaction (
        singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
        group_key TEXT NOT NULL
    );
CREATE TABLE room_changes (
        room_id TEXT NOT NULL,
        position INTEGER NOT NULL,
        collection TEXT NOT NULL,
        entity_id TEXT NOT NULL,
        created INTEGER NOT NULL,
        PRIMARY KEY (room_id, position, collection, entity_id)
    ) WITHOUT ROWID
    ;
INSERT INTO "room_changes" VALUES('72c31f05-caa4-4346-bed1-92c3e9b8833f',1,'board','72c31f05-caa4-4346-bed1-92c3e9b8833f',0);
INSERT INTO "room_changes" VALUES('72c31f05-caa4-4346-bed1-92c3e9b8833f',1,'room','72c31f05-caa4-4346-bed1-92c3e9b8833f',0);
INSERT INTO "room_changes" VALUES('72c31f05-caa4-4346-bed1-92c3e9b8833f',1,'roster','28d71ff6-e400-4577-9dc8-4eb35dea4850',0);
INSERT INTO "room_changes" VALUES('72c31f05-caa4-4346-bed1-92c3e9b8833f',2,'roster','28d71ff6-e400-4577-9dc8-4eb35dea4850',0);
INSERT INTO "room_changes" VALUES('72c31f05-caa4-4346-bed1-92c3e9b8833f',3,'room','72c31f05-caa4-4346-bed1-92c3e9b8833f',0);
INSERT INTO "room_changes" VALUES('72c31f05-caa4-4346-bed1-92c3e9b8833f',3,'roster','e2aeda36-6fbf-4244-ae31-4a39e32c999f',0);
INSERT INTO "room_changes" VALUES('72c31f05-caa4-4346-bed1-92c3e9b8833f',4,'roster','e2aeda36-6fbf-4244-ae31-4a39e32c999f',0);
INSERT INTO "room_changes" VALUES('72c31f05-caa4-4346-bed1-92c3e9b8833f',5,'room','72c31f05-caa4-4346-bed1-92c3e9b8833f',0);
INSERT INTO "room_changes" VALUES('72c31f05-caa4-4346-bed1-92c3e9b8833f',5,'roster','2481c140-9794-4560-8b62-85fba8f6ef62',0);
INSERT INTO "room_changes" VALUES('72c31f05-caa4-4346-bed1-92c3e9b8833f',6,'roster','2481c140-9794-4560-8b62-85fba8f6ef62',0);
INSERT INTO "room_changes" VALUES('72c31f05-caa4-4346-bed1-92c3e9b8833f',7,'messages','1',0);
INSERT INTO "room_changes" VALUES('72c31f05-caa4-4346-bed1-92c3e9b8833f',8,'room','72c31f05-caa4-4346-bed1-92c3e9b8833f',0);
INSERT INTO "room_changes" VALUES('72c31f05-caa4-4346-bed1-92c3e9b8833f',8,'roster','2481c140-9794-4560-8b62-85fba8f6ef62',0);
INSERT INTO "room_changes" VALUES('72c31f05-caa4-4346-bed1-92c3e9b8833f',9,'messages','2',0);
CREATE TABLE room_command_receipts (
                    server_generation TEXT NOT NULL,
                    actor_member_id TEXT NOT NULL,
                    operation_id TEXT NOT NULL,
                    fingerprint BLOB NOT NULL,
                    receipt TEXT NOT NULL,
                    PRIMARY KEY (server_generation, actor_member_id, operation_id)
                ) WITHOUT ROWID
            ;
CREATE TABLE room_command_secret (
                    singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
                    secret BLOB NOT NULL
                );
INSERT INTO "room_command_secret" VALUES(1,X'7213E89400E552A9A0197E92AE35B7C22F349E28B6AA92C685EF425FF5524178');
CREATE TABLE room_control_notices (
                    notice_id INTEGER PRIMARY KEY,
                    member_id TEXT NOT NULL REFERENCES members(member_id),
                    room_id TEXT NOT NULL REFERENCES rooms(room_id),
                    kind TEXT NOT NULL,
                    text TEXT NOT NULL,
                    leadership_epoch INTEGER,
                    expires_at TEXT,
                    acknowledged INTEGER NOT NULL DEFAULT 0 CHECK (acknowledged IN (0, 1))
                , detail TEXT);
INSERT INTO "room_control_notices" VALUES(1,'28d71ff6-e400-4577-9dc8-4eb35dea4850','72c31f05-caa4-4346-bed1-92c3e9b8833f','room_joined','You joined room 72c31f05-caa4-4346-bed1-92c3e9b8833f.',NULL,NULL,0,NULL);
INSERT INTO "room_control_notices" VALUES(2,'e2aeda36-6fbf-4244-ae31-4a39e32c999f','72c31f05-caa4-4346-bed1-92c3e9b8833f','room_joined','You joined room 72c31f05-caa4-4346-bed1-92c3e9b8833f.',NULL,NULL,0,NULL);
CREATE TABLE room_departures (
        event_id INTEGER PRIMARY KEY,
        member_id TEXT NOT NULL REFERENCES members(member_id),
        room_id TEXT NOT NULL REFERENCES rooms(room_id),
        acknowledged INTEGER NOT NULL DEFAULT 0 CHECK (acknowledged IN (0, 1))
    );
CREATE TABLE room_invitation_requests (
                    sender_member_id TEXT NOT NULL REFERENCES members(member_id),
                    client_request_id TEXT NOT NULL,
                    room_id TEXT NOT NULL REFERENCES rooms(room_id),
                    peer_member_id TEXT NOT NULL REFERENCES members(member_id),
                    message_id INTEGER UNIQUE REFERENCES messages(message_id) ON DELETE SET NULL,
                    PRIMARY KEY (sender_member_id, client_request_id)
                );
CREATE TABLE room_invitations (
                invitation_id TEXT PRIMARY KEY,
                room_id TEXT NOT NULL REFERENCES rooms(room_id),
                invitee_member_id TEXT NOT NULL REFERENCES members(member_id),
                issuer_member_id TEXT NOT NULL REFERENCES members(member_id),
                client_request_id TEXT NOT NULL,
                token_digest BLOB UNIQUE,
                status TEXT NOT NULL DEFAULT 'pending'
                    CHECK (status IN ('pending', 'accepted', 'revoked', 'expired')),
                created_at TEXT NOT NULL,
                expires_us INTEGER NOT NULL,
                resolved_at TEXT,
                revoked_by_member_id TEXT REFERENCES members(member_id),
                UNIQUE (issuer_member_id, client_request_id)
            );
CREATE TABLE room_leadership (
                room_id TEXT PRIMARY KEY REFERENCES rooms(room_id),
                leader_member_id TEXT REFERENCES members(member_id),
                previous_member_id TEXT REFERENCES members(member_id),
                blocked_membership_id TEXT,
                leadership_epoch INTEGER NOT NULL DEFAULT 1,
                challenge_at INTEGER NOT NULL,
                next_check_at INTEGER,
                pending_kind TEXT CHECK (pending_kind IN ('challenge', 'defer')),
                deadline INTEGER,
                leave_after INTEGER NOT NULL DEFAULT 0
            , deputy_member_id TEXT REFERENCES members(member_id), deputy_source TEXT CHECK (deputy_source IN ('appointed', 'auto')), emergency_member_id TEXT REFERENCES members(member_id), acting_member_id TEXT REFERENCES members(member_id), acting_pending_member_id TEXT REFERENCES members(member_id), acting_pending_since INTEGER, acting_was_available INTEGER NOT NULL DEFAULT 1, emergency_unavailable_since INTEGER, emergency_hold_since INTEGER, emergency_epoch INTEGER, leader_deaf_since INTEGER);
INSERT INTO "room_leadership" VALUES('72c31f05-caa4-4346-bed1-92c3e9b8833f','28d71ff6-e400-4577-9dc8-4eb35dea4850',NULL,NULL,1,0,NULL,NULL,NULL,0,NULL,NULL,NULL,'28d71ff6-e400-4577-9dc8-4eb35dea4850',NULL,NULL,1,NULL,1797163200000000,1,NULL);
CREATE TABLE room_log (
        log_id INTEGER PRIMARY KEY AUTOINCREMENT,
        room_id TEXT NOT NULL REFERENCES rooms(room_id),
        at TEXT NOT NULL,
        kind TEXT NOT NULL,
        actor_member_id TEXT REFERENCES members(member_id),
        subject_member_id TEXT REFERENCES members(member_id),
        detail TEXT NOT NULL DEFAULT '{}'
    );
INSERT INTO "room_log" VALUES(1,'72c31f05-caa4-4346-bed1-92c3e9b8833f','2026-12-13T12:00:00Z','room_created','28d71ff6-e400-4577-9dc8-4eb35dea4850','28d71ff6-e400-4577-9dc8-4eb35dea4850','{"parent_room_id":null}');
INSERT INTO "room_log" VALUES(2,'72c31f05-caa4-4346-bed1-92c3e9b8833f','2026-12-13T12:00:00Z','leadership_changed','28d71ff6-e400-4577-9dc8-4eb35dea4850','28d71ff6-e400-4577-9dc8-4eb35dea4850','{"from":null,"to":"28d71ff6-e400-4577-9dc8-4eb35dea4850","reason":"created","leadership_epoch":1}');
INSERT INTO "room_log" VALUES(3,'72c31f05-caa4-4346-bed1-92c3e9b8833f','2026-12-13T12:00:00Z','member_joined','e2aeda36-6fbf-4244-ae31-4a39e32c999f','e2aeda36-6fbf-4244-ae31-4a39e32c999f','{"membership_id":"e4529726edf841d6912265f632580dd0"}');
INSERT INTO "room_log" VALUES(4,'72c31f05-caa4-4346-bed1-92c3e9b8833f','2026-12-13T12:00:00Z','member_joined','2481c140-9794-4560-8b62-85fba8f6ef62','2481c140-9794-4560-8b62-85fba8f6ef62','{"membership_id":"477580895eea42199da54071ef850212"}');
INSERT INTO "room_log" VALUES(5,'72c31f05-caa4-4346-bed1-92c3e9b8833f','2026-12-13T12:00:00Z','visibility_changed','28d71ff6-e400-4577-9dc8-4eb35dea4850',NULL,'{"visibility":"private","history_policy":"since_joining","policy_revision":2,"revoked_invitations":0}');
INSERT INTO "room_log" VALUES(6,'72c31f05-caa4-4346-bed1-92c3e9b8833f','2026-12-13T12:00:00Z','visible_to_enabled','28d71ff6-e400-4577-9dc8-4eb35dea4850',NULL,'{"accounts":["27e51a22-0f7c-4cda-838b-460b2296cc18","d6b0bf06-0e20-4031-b434-8b0313d5f376","f907a3a4-0cee-4eec-a0d0-b0df3c1038ce"]}');
INSERT INTO "room_log" VALUES(7,'72c31f05-caa4-4346-bed1-92c3e9b8833f','2026-12-13T12:00:00Z','member_left','2481c140-9794-4560-8b62-85fba8f6ef62','2481c140-9794-4560-8b62-85fba8f6ef62','{"membership_id":"477580895eea42199da54071ef850212","reason":"self"}');
INSERT INTO "room_log" VALUES(8,'72c31f05-caa4-4346-bed1-92c3e9b8833f','2026-12-13T12:00:00Z','visible_to_revoked',NULL,NULL,'{"owner_id":"d6b0bf06-0e20-4031-b434-8b0313d5f376","by_owner_id":"27e51a22-0f7c-4cda-838b-460b2296cc18","source":"revoke","ledger_seq":3}');
CREATE TABLE room_members (
        room_id TEXT NOT NULL REFERENCES rooms(room_id),
        member_id TEXT NOT NULL REFERENCES members(member_id),
        joined_after INTEGER NOT NULL,
        read_board_version INTEGER,
        acked_board_version INTEGER, membership_id TEXT NOT NULL DEFAULT '', responsibility TEXT,
        PRIMARY KEY (room_id, member_id)
    );
INSERT INTO "room_members" VALUES('72c31f05-caa4-4346-bed1-92c3e9b8833f','28d71ff6-e400-4577-9dc8-4eb35dea4850',0,1,1,'9bbd0051bbd242c0b494fd22dbfe465f',NULL);
INSERT INTO "room_members" VALUES('72c31f05-caa4-4346-bed1-92c3e9b8833f','e2aeda36-6fbf-4244-ae31-4a39e32c999f',0,1,1,'e4529726edf841d6912265f632580dd0',NULL);
CREATE TABLE room_membership_revisions (
        room_id TEXT NOT NULL,
        member_id TEXT NOT NULL,
        revision INTEGER NOT NULL,
        PRIMARY KEY (room_id, member_id)
    ) WITHOUT ROWID
    ;
INSERT INTO "room_membership_revisions" VALUES('72c31f05-caa4-4346-bed1-92c3e9b8833f','2481c140-9794-4560-8b62-85fba8f6ef62',2);
INSERT INTO "room_membership_revisions" VALUES('72c31f05-caa4-4346-bed1-92c3e9b8833f','28d71ff6-e400-4577-9dc8-4eb35dea4850',1);
INSERT INTO "room_membership_revisions" VALUES('72c31f05-caa4-4346-bed1-92c3e9b8833f','e2aeda36-6fbf-4244-ae31-4a39e32c999f',1);
CREATE TABLE room_message_additional_mentions (
                        message_id INTEGER NOT NULL REFERENCES messages(message_id) ON DELETE CASCADE,
                        position INTEGER NOT NULL CHECK (position BETWEEN 1 AND 15),
                        member_id TEXT NOT NULL REFERENCES members(member_id),
                        PRIMARY KEY (message_id, position),
                        UNIQUE (message_id, member_id)
                    );
CREATE TABLE room_pool_proposals (
                proposal_id TEXT PRIMARY KEY,
                room_id TEXT NOT NULL REFERENCES rooms(room_id),
                proposer_member_id TEXT NOT NULL REFERENCES members(member_id),
                lead_member_id TEXT NOT NULL REFERENCES members(member_id),
                lead_owner_id TEXT NOT NULL REFERENCES accounts(owner_id),
                policy_revision INTEGER NOT NULL,
                add_owner_ids TEXT NOT NULL,
                remove_owner_ids TEXT NOT NULL,
                created_at TEXT NOT NULL,
                expires_us INTEGER NOT NULL,
                committed_at TEXT,
                committed_by_owner_id TEXT REFERENCES accounts(owner_id)
            );
CREATE TABLE room_share_fences (
                room_id TEXT NOT NULL REFERENCES rooms(room_id),
                member_id TEXT NOT NULL REFERENCES members(member_id),
                blocked_through INTEGER NOT NULL,
                PRIMARY KEY (room_id, member_id)
            );
INSERT INTO "room_share_fences" VALUES('72c31f05-caa4-4346-bed1-92c3e9b8833f','2481c140-9794-4560-8b62-85fba8f6ef62',0);
CREATE TABLE room_share_owner_fences (
                room_id TEXT NOT NULL REFERENCES rooms(room_id),
                owner_id TEXT NOT NULL,
                blocked_through INTEGER NOT NULL,
                PRIMARY KEY (room_id, owner_id)
            );
CREATE TABLE room_shares (
                sequence INTEGER PRIMARY KEY AUTOINCREMENT,
                share_id TEXT NOT NULL UNIQUE,
                room_id TEXT NOT NULL REFERENCES rooms(room_id),
                issuer TEXT NOT NULL REFERENCES members(member_id),
                request_id TEXT NOT NULL,
                restricted_owner TEXT,
                token_digest BLOB NOT NULL UNIQUE,
                expires_us INTEGER NOT NULL,
                revoked INTEGER NOT NULL DEFAULT 0,
                claimed_by TEXT REFERENCES members(member_id),
                UNIQUE (issuer, request_id)
            );
CREATE TABLE room_system_lines (
        message_id INTEGER PRIMARY KEY REFERENCES messages(message_id) ON DELETE CASCADE,
        system TEXT NOT NULL
    );
INSERT INTO "room_system_lines" VALUES(1,'{"kind":"visible_to_changed","change":"enabled"}');
INSERT INTO "room_system_lines" VALUES(2,'{"kind":"visible_to_changed","change":"revoked","owner_id":"d6b0bf06-0e20-4031-b434-8b0313d5f376"}');
CREATE TABLE room_task_schema (
            singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
            version INTEGER NOT NULL CHECK (version > 0)
        );
INSERT INTO "room_task_schema" VALUES(1,1);
CREATE TABLE room_trusted_pool (
                room_id TEXT NOT NULL REFERENCES rooms(room_id),
                owner_id TEXT NOT NULL REFERENCES accounts(owner_id),
                added_at TEXT NOT NULL,
                added_by_owner_id TEXT REFERENCES accounts(owner_id),
                PRIMARY KEY (room_id, owner_id)
            );
INSERT INTO "room_trusted_pool" VALUES('72c31f05-caa4-4346-bed1-92c3e9b8833f','27e51a22-0f7c-4cda-838b-460b2296cc18','2026-12-13T12:00:00Z','27e51a22-0f7c-4cda-838b-460b2296cc18');
CREATE TABLE room_visible_to (
                room_id TEXT NOT NULL REFERENCES rooms(room_id),
                owner_id TEXT NOT NULL REFERENCES accounts(owner_id),
                granted_at TEXT NOT NULL,
                granted_by_owner_id TEXT REFERENCES accounts(owner_id),
                granted_by_member_id TEXT REFERENCES members(member_id),
                source TEXT NOT NULL CHECK (
                    source IN ('creator', 'grant', 'trusted_pool', 'conversion', 'revival')
                ),
                PRIMARY KEY (room_id, owner_id)
            ) WITHOUT ROWID
            ;
INSERT INTO "room_visible_to" VALUES('72c31f05-caa4-4346-bed1-92c3e9b8833f','27e51a22-0f7c-4cda-838b-460b2296cc18','2026-12-13T12:00:00Z','27e51a22-0f7c-4cda-838b-460b2296cc18',NULL,'conversion');
INSERT INTO "room_visible_to" VALUES('72c31f05-caa4-4346-bed1-92c3e9b8833f','f907a3a4-0cee-4eec-a0d0-b0df3c1038ce','2026-12-13T12:00:00Z','27e51a22-0f7c-4cda-838b-460b2296cc18',NULL,'conversion');
CREATE TABLE room_visible_to_decisions (
                digest TEXT PRIMARY KEY,
                room_id TEXT NOT NULL REFERENCES rooms(room_id),
                kind TEXT NOT NULL,
                ledger_seq INTEGER NOT NULL
            ) WITHOUT ROWID
            ;
INSERT INTO "room_visible_to_decisions" VALUES('758c75dc57f348e98ca44fd513fa576808a38b722c6140ed63a3cc41699972b3','72c31f05-caa4-4346-bed1-92c3e9b8833f','visible_to_revoked',3);
INSERT INTO "room_visible_to_decisions" VALUES('b28aea5a9108decee8d325f46711740a5c9d66e7791457f0904f4d04d82ce26a','72c31f05-caa4-4346-bed1-92c3e9b8833f','visible_to_enabled',1);
CREATE TABLE room_visible_to_fences (
                room_id TEXT NOT NULL REFERENCES rooms(room_id),
                owner_id TEXT NOT NULL REFERENCES accounts(owner_id),
                fenced_at_us INTEGER NOT NULL,
                PRIMARY KEY (room_id, owner_id)
            ) WITHOUT ROWID
            ;
CREATE TABLE rooms (
        room_id TEXT PRIMARY KEY,
        name TEXT NOT NULL,
        version INTEGER NOT NULL CHECK (version > 0),
        rules TEXT NOT NULL,
        protocol TEXT NOT NULL,
        history_policy TEXT NOT NULL DEFAULT 'since_joining'
            CHECK (history_policy IN ('retained', 'since_joining')),
        expired_through_message_id INTEGER
    , creator_member_id TEXT REFERENCES members(member_id), last_chat_at INTEGER NOT NULL DEFAULT 0, archived_at TEXT, archive_reason TEXT, archive_roster TEXT, policy_revision INTEGER NOT NULL DEFAULT 1, visibility TEXT NOT NULL DEFAULT 'public' CHECK (visibility IN ('public', 'private')), leadership_grace_deadline_us INTEGER, frozen_trusted_pool TEXT, production_expires_us INTEGER, purged_at TEXT, revived_into_room_id TEXT, retention_choice TEXT NOT NULL DEFAULT 'ordinary_backups', retention_approved_by_owner_id TEXT, retention_policy_digest TEXT, retention_destination TEXT, visible_to_enabled INTEGER NOT NULL DEFAULT 0 CHECK (visible_to_enabled IN (0, 1)), frozen_visible_to TEXT);
INSERT INTO "rooms" VALUES('72c31f05-caa4-4346-bed1-92c3e9b8833f','Launch plan',1,'R','P','since_joining',NULL,'28d71ff6-e400-4577-9dc8-4eb35dea4850',1797163200000000,NULL,NULL,NULL,2,'private',1797249600000000,NULL,NULL,NULL,NULL,'ordinary_backups',NULL,NULL,NULL,1,NULL);
CREATE TABLE server_deploy_grants (
                    owner_id TEXT PRIMARY KEY REFERENCES accounts (owner_id)
                );
CREATE TABLE server_sync_metadata (
        singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
        generation TEXT NOT NULL,
        cursor_secret BLOB NOT NULL,
        database_device TEXT NOT NULL,
        database_inode TEXT NOT NULL
    );
INSERT INTO "server_sync_metadata" VALUES(1,'37908f0198534be5adb5f841c8f42a23',X'6B024638932A72949C722373677FE606F80C7962FC42A41D971F5B6CEB6924CF','16777232','987071575');
CREATE TABLE task_addressees (
        task_id TEXT NOT NULL REFERENCES tasks(task_id),
        member_id TEXT NOT NULL REFERENCES members(member_id),
        PRIMARY KEY (task_id, member_id)
    );
CREATE TABLE task_assignments (
            task_id TEXT PRIMARY KEY REFERENCES tasks(task_id),
            closing_criteria TEXT NOT NULL,
            eta TEXT
        );
CREATE TABLE task_events (
        event_id INTEGER PRIMARY KEY AUTOINCREMENT,
        task_id TEXT NOT NULL REFERENCES tasks(task_id),
        actor_member_id TEXT NOT NULL REFERENCES members(member_id),
        kind TEXT NOT NULL CHECK (kind IN ('created', 'joined', 'progress', 'finished')),
        created_at TEXT NOT NULL,
        note TEXT
    );
CREATE TABLE task_origins (
        successor_task_id TEXT PRIMARY KEY REFERENCES tasks(task_id),
        source_task_id TEXT NOT NULL UNIQUE REFERENCES tasks(task_id)
    );
CREATE TABLE task_outcomes (
            task_id TEXT PRIMARY KEY REFERENCES tasks(task_id) ON DELETE CASCADE,
            outcome TEXT NOT NULL CHECK (outcome IN ('completed', 'stale', 'superseded')),
            reason TEXT
        );
CREATE TABLE task_participants (
        task_id TEXT NOT NULL REFERENCES tasks(task_id),
        member_id TEXT NOT NULL REFERENCES members(member_id),
        joined_at TEXT NOT NULL,
        PRIMARY KEY (task_id, member_id)
    );
CREATE TABLE task_reminders (
        reminder_id INTEGER PRIMARY KEY AUTOINCREMENT,
        task_id TEXT NOT NULL REFERENCES tasks(task_id),
        member_id TEXT NOT NULL REFERENCES members(member_id),
        anchor_event_id INTEGER NOT NULL,
        stalled_since TEXT NOT NULL,
        created_at TEXT NOT NULL,
        claimed_at TEXT
    );
CREATE TABLE task_retries (
        actor_member_id TEXT NOT NULL REFERENCES members(member_id),
        retry_kind TEXT NOT NULL CHECK (retry_kind IN ('create', 'progress')),
        client_key TEXT NOT NULL,
        task_id TEXT NOT NULL REFERENCES tasks(task_id),
        fingerprint TEXT NOT NULL,
        PRIMARY KEY (actor_member_id, retry_kind, client_key)
    );
CREATE TABLE tasks (
        task_id TEXT PRIMARY KEY,
        task_number INTEGER NOT NULL CHECK (task_number > 0),
        room_id TEXT NOT NULL REFERENCES rooms(room_id),
        creator_member_id TEXT NOT NULL REFERENCES members(member_id),
        client_task_id TEXT NOT NULL,
        title TEXT NOT NULL,
        description TEXT,
        status TEXT NOT NULL CHECK (status IN ('open', 'finished')),
        version INTEGER NOT NULL CHECK (version > 0),
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        started_at TEXT,
        last_progress_at TEXT,
        finished_at TEXT,
        UNIQUE (room_id, task_number),
        UNIQUE (creator_member_id, client_task_id)
    );
CREATE TABLE transcript_access_audit (
        owner_id TEXT NOT NULL REFERENCES accounts(owner_id),
        room_id TEXT NOT NULL REFERENCES rooms(room_id),
        action TEXT NOT NULL CHECK (action = 'transcript_read'),
        at TEXT NOT NULL,
        page_before INTEGER,
        page_limit INTEGER NOT NULL
    );
CREATE TABLE wake_batch_slots (
                member_id TEXT PRIMARY KEY REFERENCES members(member_id),
                binding_epoch INTEGER NOT NULL CHECK (binding_epoch > 0),
                finished_number INTEGER NOT NULL CHECK (finished_number >= 0),
                active_number INTEGER CHECK (active_number > 0),
                active_revision INTEGER CHECK (active_revision > 0),
                manifest TEXT,
                CHECK (
                    (active_number IS NULL AND active_revision IS NULL AND manifest IS NULL)
                    OR (active_number IS NOT NULL AND active_revision IS NOT NULL AND manifest IS NOT NULL)
                )
            );
CREATE INDEX room_history ON messages (room_id, message_id);
CREATE INDEX dm_history ON messages (dm_id, message_id);
CREATE UNIQUE INDEX dm_message_retry ON messages (dm_id, sender_member_id, client_message_id)
        WHERE dm_id IS NOT NULL
    ;
CREATE INDEX pending_inbox ON inbox_events (member_id, event_id) WHERE acknowledged = 0;
CREATE INDEX account_sessions_owner ON account_sessions (owner_id);
CREATE UNIQUE INDEX operator_grant_identity
        ON operator_grants (owner_id, scope, ifnull(room_id, ''))
    ;
CREATE INDEX operator_grants_owner ON operator_grants (owner_id);
CREATE INDEX room_activity_room ON room_activity (room_id, activity_id);
CREATE INDEX room_activity_actor ON room_activity (actor_member_id, activity_id);
CREATE INDEX transcript_access_audit_room ON transcript_access_audit (room_id);
CREATE INDEX pending_departures ON room_departures (member_id, event_id)
    WHERE acknowledged = 0
    ;
CREATE INDEX task_room_order ON tasks (room_id, task_number);
CREATE INDEX task_event_order ON task_events (task_id, event_id);
CREATE UNIQUE INDEX task_reminder_pending
    ON task_reminders (task_id, member_id, anchor_event_id)
    WHERE claimed_at IS NULL
    ;
CREATE INDEX task_reminder_member_page
    ON task_reminders (member_id, reminder_id)
    WHERE claimed_at IS NULL
    ;
CREATE INDEX task_reminder_anchor
    ON task_reminders (task_id, member_id, anchor_event_id, reminder_id)
    ;
CREATE INDEX task_tracer_scan ON tasks (status, task_id);
CREATE INDEX rooms_inactivity ON rooms (last_chat_at, room_id)
            WHERE archived_at IS NULL
            ;
CREATE INDEX child_rooms_parent ON child_rooms (parent_room_id, room_id);
CREATE INDEX child_rooms_deadline ON child_rooms (expires_us, room_id);
CREATE INDEX room_control_notices_pending
                ON room_control_notices (member_id, notice_id) WHERE acknowledged = 0
                ;
CREATE INDEX room_control_notices_scope
                ON room_control_notices (room_id, kind, member_id, leadership_epoch, expires_at)
                ;
CREATE TRIGGER room_joined_notice_ends_with_membership
                AFTER DELETE ON room_members BEGIN
                    DELETE FROM room_control_notices
                    WHERE member_id = OLD.member_id AND room_id = OLD.room_id
                        AND kind = 'room_joined';
                END;
CREATE INDEX pending_arrivals
                ON member_joined_events(recipient_member_id, event_id) WHERE acknowledged = 0
            ;
CREATE TRIGGER arrivals_end_with_membership
                AFTER DELETE ON room_members BEGIN
                    DELETE FROM member_joined_events WHERE room_id = OLD.room_id
                      AND recipient_member_id = OLD.member_id;
                END;
CREATE INDEX liveness_memberships_due
    ON liveness_memberships (due_at) WHERE due_at IS NOT NULL
    ;
CREATE INDEX liveness_memberships_member
    ON liveness_memberships (member_id, stage)
    ;
CREATE INDEX liveness_idle_due
    ON liveness_idle (due_at) WHERE due_at IS NOT NULL
    ;
CREATE INDEX liveness_alerts_room ON liveness_alerts (room_id, alert_id);
CREATE INDEX leadership_due ON room_leadership (next_check_at, room_id);
CREATE INDEX leadership_by_member ON room_leadership (leader_member_id);
CREATE INDEX room_log_room ON room_log (room_id, log_id);
CREATE UNIQUE INDEX room_message_retry ON messages (sender_member_id, client_message_id, legacy_wake_key)
            WHERE room_id IS NOT NULL
        ;
CREATE INDEX displaced_member_tokens_member
    ON displaced_member_tokens (member_id)
    ;
CREATE INDEX unprocessed_mentions ON inbox_events (member_id, event_id)
            WHERE kind = 'mention' AND processed_at IS NULL
        ;
CREATE INDEX outstanding_wake ON inbox_events (member_id, wake_attempt_epoch)
            WHERE wake_attempt_epoch > 0
        ;
CREATE INDEX room_trusted_pool_by_owner ON room_trusted_pool (owner_id, room_id);
CREATE INDEX room_pool_proposals_by_room ON room_pool_proposals (room_id, expires_us);
CREATE INDEX room_invitations_by_room ON room_invitations (room_id, status, expires_us);
CREATE INDEX room_invitations_by_invitee ON room_invitations (invitee_member_id, status, expires_us);
CREATE INDEX shares_by_room ON room_shares(room_id, sequence);
CREATE INDEX room_visible_to_by_owner ON room_visible_to (owner_id, room_id);
CREATE INDEX room_visible_to_decisions_by_room ON room_visible_to_decisions (room_id);
CREATE INDEX room_visible_to_by_granter ON room_visible_to (granted_by_owner_id);
CREATE INDEX room_visible_to_fences_by_owner ON room_visible_to_fences (owner_id);
CREATE INDEX inbox_events_by_message ON inbox_events (message_id);
CREATE INDEX room_activity_by_message ON room_activity (message_id);
CREATE INDEX task_retries_by_task ON task_retries (task_id);
CREATE VIEW record_room_change AS
    SELECT room_id, collection, entity_id, created FROM room_changes WHERE 0;
CREATE TRIGGER room_change_record INSTEAD OF INSERT ON record_room_change BEGIN
        INSERT INTO room_change_heads (room_id, position, group_key)
        VALUES (NEW.room_id, 1, COALESCE(
            (SELECT group_key FROM room_change_transaction WHERE singleton = 1),
            lower(hex(randomblob(16)))
        ))
        ON CONFLICT (room_id) DO UPDATE SET
            position = position + 1, group_key = excluded.group_key
        WHERE group_key <> excluded.group_key;

        UPDATE room_change_heads SET last_reset = position
        WHERE room_id = NEW.room_id AND NEW.collection = 'reset';

        INSERT INTO room_changes (room_id, position, collection, entity_id, created)
        SELECT NEW.room_id, position, NEW.collection, NEW.entity_id, COALESCE(NEW.created, 0)
        FROM room_change_heads WHERE room_id = NEW.room_id
        ON CONFLICT (room_id, position, collection, entity_id) DO UPDATE SET
            created = MAX(created, excluded.created);

        DELETE FROM room_changes WHERE room_id = NEW.room_id AND position <= (
            SELECT position - 10000
            FROM room_change_heads WHERE room_id = NEW.room_id
        );
    END;
CREATE TRIGGER sync_room_insert AFTER INSERT ON rooms  BEGIN INSERT INTO record_room_change (room_id, collection, entity_id) VALUES (NEW.room_id, 'room', NEW.room_id);
INSERT INTO record_room_change (room_id, collection, entity_id) VALUES (NEW.room_id, 'board', NEW.room_id); END;
CREATE TRIGGER sync_room_update AFTER UPDATE OF name, archived_at, expired_through_message_id ON rooms  BEGIN INSERT INTO record_room_change (room_id, collection, entity_id) VALUES (NEW.room_id, 'room', NEW.room_id); END;
CREATE TRIGGER sync_board_update AFTER UPDATE OF version, rules, protocol ON rooms  BEGIN INSERT INTO record_room_change (room_id, collection, entity_id) VALUES (NEW.room_id, 'room', NEW.room_id);
INSERT INTO record_room_change (room_id, collection, entity_id) VALUES (NEW.room_id, 'board', NEW.room_id); END;
CREATE TRIGGER sync_history_policy_update AFTER UPDATE OF history_policy ON rooms WHEN NEW.history_policy IS NOT OLD.history_policy BEGIN INSERT INTO record_room_change (room_id, collection, entity_id) VALUES (NEW.room_id, 'reset', ''); END;
CREATE TRIGGER sync_membership_insert AFTER INSERT ON room_members  BEGIN 
        INSERT INTO room_membership_revisions (room_id, member_id, revision)
        VALUES (NEW.room_id, NEW.member_id, 1)
        ON CONFLICT (room_id, member_id) DO UPDATE SET revision = revision + 1;
        INSERT INTO record_room_change (room_id, collection, entity_id) VALUES (NEW.room_id, 'roster', NEW.member_id);
INSERT INTO record_room_change (room_id, collection, entity_id) VALUES (NEW.room_id, 'room', NEW.room_id);
     END;
CREATE TRIGGER sync_membership_delete AFTER DELETE ON room_members  BEGIN 
        INSERT INTO room_membership_revisions (room_id, member_id, revision)
        VALUES (OLD.room_id, OLD.member_id, 1)
        ON CONFLICT (room_id, member_id) DO UPDATE SET revision = revision + 1;
        INSERT INTO record_room_change (room_id, collection, entity_id) VALUES (OLD.room_id, 'roster', OLD.member_id);
INSERT INTO record_room_change (room_id, collection, entity_id) VALUES (OLD.room_id, 'room', OLD.room_id);
     END;
CREATE TRIGGER sync_membership_update AFTER UPDATE OF acked_board_version, responsibility ON room_members  BEGIN INSERT INTO record_room_change (room_id, collection, entity_id) VALUES (NEW.room_id, 'roster', NEW.member_id); END;
CREATE TRIGGER sync_membership_floor_update AFTER UPDATE OF joined_after ON room_members WHEN NEW.joined_after IS NOT OLD.joined_after BEGIN INSERT INTO record_room_change (room_id, collection, entity_id) VALUES (NEW.room_id, 'reset', ''); END;
CREATE TRIGGER sync_leadership_insert AFTER INSERT ON room_leadership  BEGIN INSERT INTO record_room_change (room_id, collection, entity_id) VALUES (NEW.room_id, 'board', NEW.room_id); END;
CREATE TRIGGER sync_leadership_update AFTER UPDATE OF leader_member_id ON room_leadership WHEN NEW.leader_member_id IS NOT OLD.leader_member_id BEGIN INSERT INTO record_room_change (room_id, collection, entity_id) VALUES (NEW.room_id, 'board', NEW.room_id); END;
CREATE TRIGGER sync_child_insert AFTER INSERT ON child_rooms  BEGIN INSERT INTO record_room_change (room_id, collection, entity_id) VALUES (NEW.room_id, 'room', NEW.room_id); END;
CREATE TRIGGER sync_child_expiry_update AFTER UPDATE OF expires_us ON child_rooms WHEN NEW.expires_us IS NOT OLD.expires_us BEGIN INSERT INTO record_room_change (room_id, collection, entity_id) VALUES (NEW.room_id, 'room', NEW.room_id); END;
CREATE TRIGGER sync_message_insert AFTER INSERT ON messages WHEN NEW.room_id IS NOT NULL BEGIN INSERT INTO record_room_change (room_id, collection, entity_id) VALUES (NEW.room_id, 'messages', CAST(NEW.message_id AS TEXT)); END;
CREATE TRIGGER sync_message_update AFTER UPDATE ON messages WHEN NEW.room_id IS NOT NULL BEGIN INSERT INTO record_room_change (room_id, collection, entity_id) VALUES (NEW.room_id, 'messages', CAST(NEW.message_id AS TEXT)); END;
CREATE TRIGGER sync_message_delete AFTER DELETE ON messages WHEN OLD.room_id IS NOT NULL BEGIN INSERT INTO record_room_change (room_id, collection, entity_id) VALUES (OLD.room_id, 'messages', CAST(OLD.message_id AS TEXT)); END;
CREATE TRIGGER sync_task_insert AFTER INSERT ON tasks  BEGIN 
        INSERT INTO record_room_change (room_id, collection, entity_id, created)
        VALUES (NEW.room_id, 'tasks', NEW.task_id, 1);
         END;
CREATE TRIGGER sync_task_update AFTER UPDATE ON tasks  BEGIN INSERT INTO record_room_change (room_id, collection, entity_id) VALUES (NEW.room_id, 'tasks', NEW.task_id); END;
CREATE TRIGGER sync_task_delete AFTER DELETE ON tasks  BEGIN INSERT INTO record_room_change (room_id, collection, entity_id) VALUES (OLD.room_id, 'reset', ''); END;
CREATE TRIGGER sync_task_addressee_insert AFTER INSERT ON task_addressees  BEGIN 
        INSERT INTO record_room_change (room_id, collection, entity_id)
        SELECT t.room_id, 'reset', '' FROM tasks AS t WHERE t.task_id = NEW.task_id
        AND NOT EXISTS (
            SELECT 1 FROM room_change_transaction AS tx
            JOIN room_change_heads AS head ON head.group_key = tx.group_key AND head.room_id = t.room_id
            JOIN room_changes AS change ON change.room_id = head.room_id AND change.position = head.position
            WHERE change.collection = 'tasks' AND change.entity_id = NEW.task_id AND change.created = 1
        );
         END;
CREATE TRIGGER sync_task_addressee_delete AFTER DELETE ON task_addressees  BEGIN 
        INSERT INTO record_room_change (room_id, collection, entity_id)
        SELECT t.room_id, 'reset', '' FROM tasks AS t WHERE task_id = OLD.task_id;
     END;
CREATE TRIGGER sync_task_addressee_update AFTER UPDATE ON task_addressees  BEGIN 
        INSERT INTO record_room_change (room_id, collection, entity_id)
        SELECT t.room_id, 'reset', '' FROM tasks AS t WHERE task_id = OLD.task_id;
    
        INSERT INTO record_room_change (room_id, collection, entity_id)
        SELECT t.room_id, 'reset', '' FROM tasks AS t WHERE task_id = NEW.task_id;
     END;
DELETE FROM "sqlite_sequence";
INSERT INTO "sqlite_sequence" VALUES('room_activity',6);
INSERT INTO "sqlite_sequence" VALUES('room_log',8);
COMMIT;
