import asyncio
import hashlib
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import main
import storage
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect


async def reply(history):
    yield 'Hello '
    yield 'there.'


class ApiTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.sockets = []
        self.env = patch.dict(
            os.environ,
            {
                'ALIA_DB_PATH': str(Path(self.temp.name) / 'test.db'),
                'ALIA_RETENTION_DAYS': '30',
                'APP_ENV': 'development',
            },
        )
        self.env.start()
        self.token = patch.object(main, 'BETA_TOKEN', '')
        self.token.start()
        self.demo = patch.object(main, 'PUBLIC_DEMO', False)
        self.demo.start()
        main.limits = main.Limits()
        self.client = TestClient(main.app)
        self.client.__enter__()

    def tearDown(self):
        for context in reversed(self.sockets):
            context.__exit__(None, None, None)
        self.client.__exit__(None, None, None)
        self.demo.stop()
        self.token.stop()
        self.env.stop()
        self.temp.cleanup()

    def connect(self, secret='a' * 64):
        context = self.client.websocket_connect('/ws/chat', headers={'origin': 'http://127.0.0.1:5173'})
        socket = context.__enter__()
        self.sockets.append(context)
        socket.send_json({'client_secret': secret})
        self.assertEqual(socket.receive_json()['type'], 'ready')
        return socket

    def message(self, **changes):
        return {'type': 'text', 'chat_session_id': 'chat-one', 'session_id': 'turn-one', 'content': 'Hi', **changes}

    def collect(self, socket):
        events = []
        while True:
            event = socket.receive_json()
            events.append(event)
            if event['type'] == 'text_stream_end':
                return events

    def test_health(self):
        body = self.client.get('/health').json()
        self.assertEqual(body['status'], 'ok')
        self.assertEqual(body['retention_days'], 30)
        self.assertEqual(body['providers']['chat'], 'groq')

    def test_allowed_origins_are_normalized_and_validated(self):
        origins = main.parse_origins(
            ' Example.B4A.run/,https://ALIA.EXAMPLE.COM/,http://127.0.0.1:5173 '
        )
        self.assertEqual(
            origins,
            {
                'https://example.b4a.run',
                'https://alia.example.com',
                'http://127.0.0.1:5173',
            },
        )
        for value in ('ftp://example.com', 'https://example.com/path', 'https://user@example.com'):
            with self.subTest(value=value), self.assertRaises(RuntimeError):
                main.parse_origins(value)

    def test_current_https_host_is_allowed_without_weakening_cross_origin_checks(self):
        with patch.object(main, 'ORIGINS', {'https://configured.example.com'}):
            self.assertTrue(
                main.origin_is_allowed('https://configured.example.com', 'different.example.com')
            )
            self.assertTrue(
                main.origin_is_allowed('https://rotating.b4a.run', 'rotating.b4a.run:443')
            )
            self.assertFalse(
                main.origin_is_allowed('https://attacker.example.com', 'rotating.b4a.run')
            )
            self.assertFalse(main.origin_is_allowed('null', 'rotating.b4a.run'))

    def test_embedded_frontend_has_security_headers(self):
        static_dir = Path(self.temp.name) / 'static'
        static_dir.mkdir()
        (static_dir / 'index.html').write_text('<h1>Alia</h1>', encoding='utf-8')
        with patch.object(main, 'STATIC_DIR', static_dir):
            response = self.client.get('/')
        self.assertEqual(response.status_code, 200)
        self.assertIn('<h1>Alia</h1>', response.text)
        self.assertEqual(response.headers['x-frame-options'], 'DENY')
        self.assertIn("connect-src 'self'", response.headers['content-security-policy'])

    def test_metrics_and_emotion_are_emitted(self):
        async def supportive_reply(history):
            yield 'I am glad this is going well.'

        with patch.object(main, 'stream_reply', supportive_reply):
            socket = self.connect()
            socket.send_json(self.message(speech_recognition_ms=250))
            events = self.collect(socket)

        self.assertTrue(any(event.get('type') == 'emotion' and event.get('value') == 'happy' for event in events))
        metrics = self.client.get('/metrics').text
        self.assertIn('alia_chat_turns_total', metrics)
        self.assertIn('alia_speech_recognition_seconds_count', metrics)

    def test_stream_ids_and_retry_are_idempotent(self):
        with patch.object(main, 'stream_reply', reply):
            socket = self.connect()
            socket.send_json(self.message())
            events = self.collect(socket)
            self.assertEqual(events[-1]['status'], 'complete')
            self.assertTrue(all(e['chat_session_id'] == 'chat-one' and e['session_id'] == 'turn-one' for e in events))
            socket.send_json(self.message())
            self.collect(socket)
        owner = hashlib.sha256(('a' * 64).encode()).hexdigest()
        self.assertEqual(len(storage.history(owner, 'chat-one')), 2)

    def test_errors_complete_without_persisting_failed_turn(self):
        async def fail(history):
            yield 'Partial'
            raise ValueError('Please retry.')
        with patch.object(main, 'stream_reply', fail):
            socket = self.connect()
            socket.send_json(self.message())
            events = self.collect(socket)
            self.assertEqual(events[-1]['status'], 'error')
            self.assertEqual(events[-2]['type'], 'error')
        owner = hashlib.sha256(('a' * 64).encode()).hexdigest()
        self.assertEqual(storage.history(owner, 'chat-one'), [])

    def test_voice_failure_preserves_successful_text(self):
        async def no_voice(*args):
            raise RuntimeError('provider down')
        with patch.object(main, 'stream_reply', reply), patch.object(main, 'synthesize', no_voice):
            socket = self.connect()
            socket.send_json(self.message(voice_mode=True))
            events = self.collect(socket)
            self.assertEqual(events[-1]['status'], 'complete')
            self.assertTrue(any(e['type'] == 'warning' for e in events))

    def test_owner_isolation_and_deletion(self):
        with patch.object(main, 'stream_reply', reply):
            socket = self.connect()
            socket.send_json(self.message())
            self.collect(socket)
            other = self.connect('b' * 64)
            other.send_json(self.message(type='delete_chat', content=''))
            self.assertEqual(other.receive_json()['type'], 'chat_deleted')
            owner = hashlib.sha256(('a' * 64).encode()).hexdigest()
            self.assertEqual(len(storage.history(owner, 'chat-one')), 2)
            self.assertEqual(storage.history(hashlib.sha256(('b' * 64).encode()).hexdigest(), 'chat-one'), [])
            socket.send_json(self.message(type='delete_chat', content=''))
            self.assertEqual(socket.receive_json()['type'], 'chat_deleted')
            self.assertEqual(storage.history(owner, 'chat-one'), [])

    def test_interrupt_emits_terminal_event(self):
        async def slow(history):
            yield 'Starting'
            await asyncio.sleep(30)
        with patch.object(main, 'stream_reply', slow):
            socket = self.connect()
            socket.send_json(self.message())
            self.assertEqual(socket.receive_json()['type'], 'accepted')
            self.assertEqual(socket.receive_json()['type'], 'text_stream')
            socket.send_json(self.message(type='interrupt'))
            self.assertEqual(socket.receive_json()['status'], 'cancelled')

    def test_origin_and_beta_access_rejected(self):
        with self.assertRaises(WebSocketDisconnect):
            with self.client.websocket_connect('/ws/chat', headers={'origin': 'https://untrusted.example'}):
                pass
        with patch.object(main, 'BETA_TOKEN', 'secret-beta-code'):
            with self.client.websocket_connect('/ws/chat', headers={'origin': 'http://127.0.0.1:5173'}) as socket:
                socket.send_json({'client_secret': 'a' * 64, 'access_token': 'wrong'})
                self.assertEqual(socket.receive_json()['type'], 'auth_error')
                with self.assertRaises(WebSocketDisconnect):
                    socket.receive_json()

    def test_invalid_payload_and_message_limit(self):
        socket = self.connect()
        socket.send_json(self.message(content='x' * 12001))
        self.assertEqual(socket.receive_json()['type'], 'protocol_error')
        owner = hashlib.sha256(('a' * 64).encode()).hexdigest()
        for _ in range(15):
            main.limits.allow(('chat', owner), 15)
        socket.send_json(self.message())
        events = self.collect(socket)
        self.assertEqual(events[0]['type'], 'error')
        self.assertEqual(events[-1]['status'], 'error')

    def test_retention_removes_expired_turns(self):
        with storage.connection() as db:
            db.execute(
                "INSERT INTO turns(owner,chat,request,user,assistant,created_at) VALUES (?,?,?,?,?,?)",
                ('owner', 'old-chat', 'old-turn', 'old', 'old', '2000-01-01 00:00:00'),
            )
        with patch.dict(os.environ, {'ALIA_RETENTION_DAYS': '1'}):
            storage.init_db()
        with storage.connection() as db:
            count = db.execute("SELECT COUNT(*) FROM turns WHERE chat='old-chat'").fetchone()[0]
        self.assertEqual(count, 0)

    def test_public_demo_bypasses_beta_token_and_keeps_rate_limits(self):
        with patch.object(main, 'BETA_TOKEN', 'secret-beta-code'), patch.object(main, 'PUBLIC_DEMO', True):
            self.assertTrue(self.client.get('/health').json()['public_demo'])
            with self.client.websocket_connect(
                '/ws/chat',
                headers={'origin': 'http://127.0.0.1:5173', 'x-forwarded-for': '203.0.113.1, 198.51.100.7'},
            ) as socket:
                socket.send_json({'client_secret': 'b' * 64})
                ready = socket.receive_json()
                self.assertEqual(ready['type'], 'ready')
                self.assertTrue(ready['public_demo'])
                owner = hashlib.sha256(('b' * 64).encode()).hexdigest()
                for _ in range(15):
                    main.limits.allow(('chat', owner), 15)
                socket.send_json(self.message())
                events = self.collect(socket)
                self.assertEqual(events[0]['type'], 'error')
                self.assertEqual(events[-1]['status'], 'error')

    def test_production_lifespan_allows_public_demo_without_beta_token(self):
        async def run_lifespan():
            async with main.lifespan(main.app):
                pass

        with (
            patch.dict(os.environ, {'APP_ENV': 'production', 'GROQ_API_KEY': 'test-key'}),
            patch.object(main, 'ORIGINS', {'https://alia-ai-companion.onrender.com'}),
            patch.object(main, 'BETA_TOKEN', ''),
            patch.object(main, 'PUBLIC_DEMO', True),
        ):
            asyncio.run(run_lifespan())

        with (
            patch.dict(os.environ, {'APP_ENV': 'production', 'GROQ_API_KEY': 'test-key'}),
            patch.object(main, 'ORIGINS', {'https://alia-ai-companion.onrender.com'}),
            patch.object(main, 'BETA_TOKEN', ''),
            patch.object(main, 'PUBLIC_DEMO', False),
        ):
            with self.assertRaises(RuntimeError):
                asyncio.run(run_lifespan())

    def test_head_root_returns_200(self):
        response = self.client.head('/')
        self.assertEqual(response.status_code, 200)

    def test_metrics_token_protection(self):
        with patch.object(main, 'METRICS_TOKEN', 'secret-metrics-token'):
            self.assertEqual(self.client.get('/metrics').status_code, 401)
            self.assertEqual(
                self.client.get('/metrics', headers={'Authorization': 'Bearer wrong'}).status_code,
                401,
            )
            ok = self.client.get(
                '/metrics',
                headers={'Authorization': 'Bearer secret-metrics-token'},
            )
            self.assertEqual(ok.status_code, 200)
            self.assertIn('alia_chat_turns_total', ok.text)

    def test_per_ip_chat_burst_limit_blocks_rotating_secrets(self):
        ip = '198.51.100.42'
        for _ in range(30):
            self.assertTrue(main.limits.allow(('chat_ip', ip), 30, 60))
        with patch.object(main, 'PUBLIC_DEMO', True):
            with self.client.websocket_connect(
                '/ws/chat',
                headers={'origin': 'http://127.0.0.1:5173', 'x-forwarded-for': ip},
            ) as socket:
                socket.send_json({'client_secret': 'c' * 64})
                self.assertEqual(socket.receive_json()['type'], 'ready')
                socket.send_json(self.message())
                events = self.collect(socket)
                self.assertEqual(events[0]['type'], 'error')
                self.assertEqual(events[-1]['status'], 'error')

    def test_purge_expired_turns_works_without_init(self):
        with storage.connection() as db:
            db.execute(
                "INSERT INTO turns(owner,chat,request,user,assistant,created_at) VALUES (?,?,?,?,?,?)",
                ('owner', 'stale-chat', 'stale-turn', 'stale', 'stale', '2000-01-01 00:00:00'),
            )
            tid = db.execute("SELECT id FROM turns WHERE chat='stale-chat'").fetchone()[0]
            db.execute(
                "INSERT INTO turns_fts(turn_id,owner,chat,content) VALUES (?,?,?,?)",
                (tid, 'owner', 'stale-chat', 'stale stale'),
            )
            db.execute(
                "INSERT INTO turn_embeddings(turn_id,owner,chat,vector) VALUES (?,?,?,?)",
                (tid, 'owner', 'stale-chat', storage._pack_vector([1.0, 0.0, 0.0])),
            )
        with patch.dict(os.environ, {'ALIA_RETENTION_DAYS': '1'}):
            deleted = storage.purge_expired_turns()
        self.assertEqual(deleted, 1)
        with storage.connection() as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM turns_fts WHERE turn_id=?', (tid,)).fetchone()[0], 0)
            self.assertEqual(db.execute('SELECT COUNT(*) FROM turn_embeddings WHERE turn_id=?', (tid,)).fetchone()[0], 0)

    def test_hybrid_rag_retrieval_isolation_and_injection(self):
        owner_a = hashlib.sha256(('a' * 64).encode()).hexdigest()
        owner_b = hashlib.sha256(('b' * 64).encode()).hexdigest()
        # Store an older turn in chat-old with both FTS5 text and embedding
        tid = storage.save_turn(
            owner_a,
            'chat-old',
            'req-old',
            'My favorite food in Kyoto is matcha ramen at Gion.',
            'I will remember matcha ramen in Kyoto!',
            embedding=[1.0, 0.0, 0.0, 0.0],
        )
        self.assertIsNotNone(tid)

        # Lexical FTS5 cross-chat recall works for owner A
        fts_hits = storage.retrieve_memories(owner_a, 'Where was my favorite Kyoto ramen?', limit=3)
        self.assertEqual(len(fts_hits), 1)
        self.assertEqual(fts_hits[0]['turn_id'], tid)

        # Semantic-only recall works even with zero keyword overlap
        sem_hits = storage.retrieve_memories(
            owner_a,
            'unrelated wording',
            query_embedding=[0.98, 0.05, 0.0, 0.0],
            limit=3,
        )
        self.assertEqual(len(sem_hits), 1)
        self.assertEqual(sem_hits[0]['turn_id'], tid)

        # Strict owner isolation: owner B gets ZERO memories from owner A
        self.assertEqual(
            storage.retrieve_memories(owner_b, 'Kyoto matcha ramen', query_embedding=[1.0, 0.0, 0.0, 0.0]),
            [],
        )

        # WebSocket chat injects <retrieved_memories> into prompt messages
        captured_messages = []

        async def capture_reply(messages):
            captured_messages.extend(messages)
            yield 'Matcha ramen in Gion!'

        with patch.object(main, 'stream_reply', capture_reply):
            socket = self.connect('a' * 64)
            socket.send_json(self.message(chat_session_id='chat-new', session_id='turn-rag', content='What was my favorite Kyoto ramen?'))
            events = self.collect(socket)
            self.assertEqual(events[-1]['status'], 'complete')
        self.assertTrue(any('<retrieved_memories>' in m['content'] for m in captured_messages if m['role'] == 'system'))

        # Deletion cleans turns, turns_fts, and turn_embeddings for chat-old
        storage.delete_chat(owner_a, 'chat-old')
        remaining_ids = {hit['turn_id'] for hit in storage.retrieve_memories(owner_a, 'Kyoto matcha ramen')}
        self.assertNotIn(tid, remaining_ids)
        with storage.connection() as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM turns_fts WHERE turn_id=?', (tid,)).fetchone()[0], 0)
            self.assertEqual(db.execute('SELECT COUNT(*) FROM turn_embeddings WHERE turn_id=?', (tid,)).fetchone()[0], 0)
        # Deleting chat-new removes the follow-up turn as well
        storage.delete_chat(owner_a, 'chat-new')
        self.assertEqual(storage.retrieve_memories(owner_a, 'Kyoto matcha ramen'), [])


if __name__ == '__main__':
    unittest.main()
