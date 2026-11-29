"""Checks for wake gating, alignment, pairing and the Pi protocol."""
import io
import json
import os
from pathlib import Path
import re
import socket
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from urllib.parse import urlencode
import urllib.error
import urllib.request
import wave

import numpy as np

SCRATCH = tempfile.TemporaryDirectory(prefix='bitch-test-')
os.environ['BITCH_HOME'] = SCRATCH.name
os.environ['BITCH_PI_HOME'] = SCRATCH.name

import brain as pi
from core import config, gaze, memory, voice

config.update({'voice_engine': 'kokoro', 'llm_server': False})   # unit tests never load the big voice or model
from core.brain import Brain
from core.devices.base import Device
from core.hub import hub
from core.sight import Attention, HeadGesture, Sight, aim_at
from core.hearing import Hearing
from core.people import People
import macros


class WakeTests(unittest.TestCase):
    def test_only_addressed_speech_enters_the_queue(self):
        brain = Brain()
        for sentence in ['Playing in the kitchen', 'Ask ChatGPT to read my calendar', 'Call her a bitch', 'The bit chart']:
            self.assertFalse(brain.submit(sentence, 'desk'), sentence)
        self.assertTrue(brain.submit('Hey, BITCH! What time is it?', 'desk'))
        self.assertEqual(brain.requests.get_nowait(), ('What time is it?', 'desk'))
        self.assertFalse(brain.submit('Hey BITCH, hi', 'desk'))

    def test_wake_address_preserves_words_before_and_after_the_name(self):
        for spoken, expected in (
            ('Tell me the time BITCH.', 'Tell me the time.'),
            ('Can you look over here, BITCH?', 'Can you look over here?'),
            ('Can you look over here BITCH please?', 'Can you look over here?'),
            ('Can you, BITCH, tell me the time?', 'Can you tell me the time?'),
        ):
            brain = Brain()
            self.assertTrue(brain.addressed(spoken, 'desk', time.monotonic()))
            self.assertTrue(brain.submit(spoken, 'desk'))
            self.assertEqual(brain.requests.get_nowait(), (expected, 'desk'))
            self.assertTrue(brain.accepted_wake)
        self.assertFalse(Brain().submit('She called me a bitch.', 'desk'))

    def test_one_followup_from_the_same_microphone(self):
        brain = Brain()
        brain.followup = ('desk', time.monotonic() + 7)
        self.assertFalse(brain.submit('Can you hear me?', 'phone'))
        self.assertTrue(brain.submit('Can you hear me?', 'desk'))
        self.assertIsNone(brain.followup)
        other = Brain()
        other.followup = ('desk', time.monotonic() - 1)
        self.assertFalse(other.submit('Can you hear me?', 'desk'))

    def test_each_turn_renews_the_conversation_on_the_same_mic(self):
        brain = Brain()
        with patch.object(hub, 'accepts', return_value=True), patch.object(brain, 'reply', return_value='Okay.'), patch.object(voice, 'say'):
            brain.start()
            for index, text in enumerate(['Hey BITCH, first', 'second turn', 'third turn', 'stop listening']):
                self.assertTrue(brain.submit(text, 'desk'))
                deadline = time.monotonic() + 2
                while brain.busy.is_set() and time.monotonic() < deadline:
                    time.sleep(0.005)
                self.assertFalse(brain.busy.is_set())
                self.assertEqual(brain.followup_seconds() > 0, index < 3)
            self.assertFalse(brain.submit('outside the window', 'desk'))

    def test_brain_can_only_queue_an_explicit_agent_request(self):
        brain = Brain()
        saved = []
        robot = SimpleNamespace(macro=lambda *args: saved.append(args) or True, handoff=True, auto_handoff=False)
        with patch.object(hub, 'get', return_value=robot), patch('core.brain.llm.chat', return_value='*waves* Got it.') as model:
            self.assertEqual(brain.reply('Could an agent help?', 'desk'), 'Got it.')
            self.assertEqual(saved, [])
            self.assertIn('I queued', brain.reply('Could you ask Chat GPT to draft a summary.', 'desk'))
            self.assertEqual(saved[0][1], 'agent')
            self.assertTrue(saved[0][2].startswith('draft a summary.'))
            self.assertIn('read aloud', saved[0][2])
            model.assert_called_once()

    def test_chatgpt_answers_come_back_and_are_spoken_without_markdown(self):
        from core import helper

        brain = Brain()
        statuses = iter([{'state': 'sending'}, {'state': 'returned', 'answer': 'As ChatGPT, **Sunny**, 64°F. [Forecast](https://x.y)'}])
        robot = SimpleNamespace(macro=lambda *args: True, handoff=True, auto_handoff=True,
                                macro_status=lambda request_id: next(statuses))
        announced = []
        brain.announce = lambda source, text, heard=None, chime=False, **kw: announced.append((source, text, heard, kw))
        with (patch.object(hub, 'get', return_value=robot), patch.object(helper.time, 'sleep'),
              patch.object(helper.threading, 'Thread')):
            self.assertIsNone(helper.start(brain, 'desk', None, "What's the weather?"))
            self.assertEqual(helper.tasks[-1]['state'], 'working')
            helper.watch(brain, 'desk', helper.tasks[-1])
        self.assertEqual(announced[0][:2], ('desk', 'Sunny, 64°F. Forecast'))
        self.assertNotIn('ChatGPT', announced[0][1])
        self.assertNotIn('ChatGPT', announced[0][2])
        self.assertEqual(helper.tasks[-1]['state'], 'done')
        self.assertTrue(helper.OUTSIDE.search("What's on my calendar tomorrow?"))
        self.assertTrue(helper.should_lookup("Give me a morning briefing."))
        # Hallucinated calendar/email or unprompted ChatGPT mentions get sanitized from the quick spoken ack.
        self.assertEqual(
            helper.sanitize_ack("Let me check your calendar and email through ChatGPT for tomorrow's weather.",
                                "What's the weather tomorrow?"),
            'Let me check.',
        )
        # Immediate 'ready' failure from Pi browser reports right away instead of hanging until timeout.
        robot.macro_status = lambda request_id: {'state': 'ready', 'reason': 'Sign in to ChatGPT in Chromium on the Pi.'}
        announced.clear()
        with patch.object(hub, 'get', return_value=robot), patch.object(helper.time, 'sleep'):
            helper.watch(brain, 'desk', {'id': 'r', 'request': 'Weather?', 'state': 'working', 'explicit': False})
        self.assertIn('signed in', announced[0][1])
        self.assertNotIn('ChatGPT', announced[0][1])
        # Explicit ChatGPT request may still name ChatGPT when reporting tab status.
        robot.macro_status = lambda request_id: {'state': 'send_unverified'}
        announced.clear()
        with patch.object(hub, 'get', return_value=robot), patch.object(helper.time, 'sleep'):
            helper.watch(brain, 'desk', {'id': 'x', 'request': 'Ask ChatGPT', 'state': 'working', 'explicit': True})
        self.assertIn('ChatGPT tab', announced[0][1])

    def test_slow_hub_request_turns_into_background_notification_and_returns_later(self):
        from core import helper

        brain = Brain()
        clock = [100.]
        statuses = iter([
            {'state': 'sending'},
            {'state': 'sending'},
            {'state': 'returned', 'answer': 'You have a 10 AM design review and clear skies at 68°F.'},
        ])
        robot = SimpleNamespace(macro=lambda *args: True, handoff=True, auto_handoff=True,
                                macro_status=lambda request_id: next(statuses))
        announced = []
        brain.announce = lambda source, text, heard=None, chime=False, **kw: announced.append((text, chime, kw))

        def fake_monotonic():
            val = clock[0]
            clock[0] += 8.
            return val

        with (patch.object(hub, 'get', return_value=robot), patch.object(helper.time, 'sleep'),
              patch.object(helper.time, 'monotonic', side_effect=fake_monotonic),
              patch.object(helper, 'spoken', side_effect=lambda ans, **kw: 'Briefing ready: ' + ans),
              patch.object(helper.threading, 'Thread')):
            helper.start(brain, 'desk', 'Brandon', 'Give me a briefing.', user_text='Give me a briefing.')
            task = helper.tasks[-1]
            self.assertTrue(helper.waiting())
            helper.watch(brain, 'desk', task)
        self.assertEqual(task['state'], 'done')
        self.assertFalse(helper.waiting())
        # First announcement was the quiet background heads-up (closing turn), second was the chime notification.
        self.assertEqual(len(announced), 2)
        self.assertTrue(announced[0][2].get('close_turn'))
        self.assertNotIn('ChatGPT', announced[0][0])
        self.assertTrue(announced[1][1])
        self.assertIn('Briefing ready:', announced[1][0])

    def test_promise_only_chatgpt_reply_retries_automatically_for_real_answer(self):
        from core import helper

        self.assertTrue(helper.is_promise_only(
            "Oh, La Crescenta! Sorry, I misunderstood your location. I'll check the forecast for La Crescenta instead."
        ))
        self.assertFalse(helper.is_promise_only(
            "Tomorrow in La Crescenta will be mostly sunny with a high of 81 degrees and a low of 55."
        ))
        self.assertFalse(helper.is_promise_only("You're free tomorrow! Nothing scheduled on your calendar."))
        self.assertFalse(helper.is_promise_only("I've drafted the email and it's ready for you to confirm."))
        self.assertIn('single-turn handoff', helper.instructions("I live in Lockercento.", []))
        self.assertIn('single reply', macros.format_prompt('Check weather'))

        brain = Brain()
        macros_sent = []
        statuses = {
            0: {'state': 'returned', 'answer': "Oh, La Crescenta! Sorry, I misunderstood your location. I'll check the forecast for La Crescenta instead."},
            1: {'state': 'returned', 'answer': 'Tomorrow in La Crescenta is mostly sunny, high of 81 degrees and low of 55.'},
        }
        seen_ids = []

        def fake_macro(req_id, name, prompt, mode):
            macros_sent.append((req_id, prompt))
            seen_ids.append(req_id)
            return True

        def fake_status(req_id):
            idx = seen_ids.index(req_id)
            return statuses[idx]

        robot = SimpleNamespace(macro=fake_macro, handoff=True, auto_handoff=True, macro_status=fake_status)
        announced = []
        brain.announce = lambda source, text, heard=None, chime=False, **kw: announced.append((source, text, heard, kw))
        with (patch.object(hub, 'get', return_value=robot), patch.object(helper.time, 'sleep'),
              patch.object(helper.threading, 'Thread')):
            self.assertIsNone(helper.start(brain, 'desk', None, 'Um, I actually live in Lockercento.'))
            task = helper.tasks[-1]
            helper.watch(brain, 'desk', task)
        self.assertEqual(len(macros_sent), 2)
        self.assertIn('La Crescenta', macros_sent[1][1])
        self.assertEqual(len(announced), 1)
        self.assertIn('81 degrees', announced[0][1])
        self.assertEqual(task['state'], 'done')

    def test_delayed_lookup_strips_realtime_sure_opener_and_uses_natural_transition(self):
        from core import helper

        self.assertEqual(
            helper.strip_realtime_opener("Sure, here's tomorrow's forecast for La Crescenta."),
            "Tomorrow's forecast for La Crescenta.",
        )
        # Fallback when LLM rewrite is unavailable still avoids "Sure, ..." and sounds natural.
        with patch('core.helper.llm.chat', side_effect=OSError('offline')):
            moved = helper.spoken(
                "Sure, here's tomorrow's forecast. High of 82 and sunny.",
                request="What's the weather tomorrow?",
                moved_on=True,
                waited=15.0,
            )
            waited = helper.spoken(
                "Sure, here's tomorrow's forecast. High of 82 and sunny.",
                request="What's the weather tomorrow?",
                moved_on=False,
                waited=14.0,
            )
        self.assertFalse(moved.lower().startswith('sure'))
        self.assertIn('info you wanted', moved.lower())
        self.assertFalse(waited.lower().startswith('sure'))
        self.assertIn('got that', waited.lower())
        # When LLM rewrite runs, any leaked "Sure," opener is still stripped.
        with patch('core.helper.llm.chat', return_value="Sure, tomorrow is 82 and sunny."):
            cleaned = helper.spoken(
                "Tomorrow is 82 and sunny.",
                request="Weather tomorrow?",
                moved_on=True,
                waited=16.0,
            )
        self.assertFalse(cleaned.lower().startswith('sure'))
        self.assertIn('82', cleaned)

    def test_mid_conversation_lookup_waits_for_pause_and_weaves_into_next_reply(self):
        from core import helper

        brain = Brain()
        brain.followup = ('desk', time.monotonic() + 24)
        brain.last_reply_end = time.monotonic()
        brain.last_reply_ended_with_question = True
        brain.turn_count = 2
        update = {
            'id': 'u1',
            'request': "What's the weather tomorrow?",
            'answer': 'Warm day in La Crescenta, high of 82 and low of 56, mostly sunny.',
            'explicit': False,
            'turn_mark': 1,
            'moved_on': True,
            'waited': 16.0,
        }
        with patch.object(hub, 'hearing', None):
            brain.announce('desk', 'Oh, I got that info you wanted — high of 82.', chime=True, polite=True, update=update)
            time.sleep(.15)
            # Must NOT barge in right after BITCH just asked a question!
            self.assertTrue(brain.requests.empty())
            self.assertEqual(len(brain.ready_updates), 1)
            # User replies to BITCH's question: brain weaves the ready update into the reply instead of interrupting.
            captured = []

            def fake_chat(messages, **kwargs):
                captured.append(messages[-1]['content'])
                return '{"v":"w","say":"Nice, glad your day is good. Oh, and I got tomorrow\'s weather back — high of 82 and mostly sunny.","end":false}'

            with patch.object(hub, 'sight', None), patch('core.brain.llm.chat', side_effect=fake_chat):
                reply = brain.reply('Pretty good, just coding.', 'desk')
            self.assertIn('82', reply)
            self.assertIn('First respond naturally to what they just said', captured[0])
            self.assertIn('high of 82', captured[0])
            self.assertEqual(brain.ready_updates, [])
            time.sleep(.45)
            # Because it was woven into the reply, the background announcer must NOT double-speak it.
            self.assertTrue(brain.requests.empty())

    def test_active_lookups_are_shared_with_brain_and_lookup_turn_preserves_ready_update(self):
        from core import helper

        brain = Brain()
        robot = SimpleNamespace(macro=lambda *a: True, handoff=True, auto_handoff=False,
                                shows=False, motion_enabled=False, show_active=False)
        entry = {
            'id': 'cal1', 'source': 'desk', 'request': 'Check my calendar tomorrow',
            'answer': "You're free tomorrow.", 'explicit': False, 'turn_mark': 0,
            'moved_on': True, 'waited': 12.0, 'delivered': False, 'in_flight': False, 'created': time.monotonic(),
        }
        brain.ready_updates.append(entry)
        fake_task = {'id': 'w1', 'request': "How's the weather today?", 'state': 'working',
                     'started': time.time() - 10, 'explicit': False, 'answer': ''}
        captured = []

        def fake_chat(messages, **kwargs):
            captured.append(messages[-1]['content'])
            return '{"do":"lookup","v":"n","say":"Let me check.","end":false,"task":"Check flights to Tokyo"}'

        with (patch.object(helper, 'tasks', [fake_task]), patch.object(hub, 'get', return_value=robot),
              patch.object(hub, 'sight', None), patch('core.brain.llm.chat', side_effect=fake_chat)):
            brain.reply('Can you search for flights to Tokyo?', 'desk')
        # Brain was told about the active weather lookup so it doesn't duplicate it.
        self.assertIn("How's the weather today?", captured[0])
        # Because this turn chose do="lookup", the ready calendar update was NOT lost — still waiting to be announced.
        self.assertEqual(len(brain.ready_updates), 1)
        self.assertFalse(brain.ready_updates[0]['delivered'])
        self.assertFalse(brain.ready_updates[0]['in_flight'])

    def test_voicechat_gets_addressed_audio_and_qwen_handles_the_local_agent_request(self):
        brain = Brain()
        audio = np.zeros(16000, dtype=np.float32)
        self.assertTrue(brain.submit('Bitch, how are you feeling?', 'desk', audio=audio))
        text, source = brain.requests.get_nowait()
        stream = SimpleNamespace(parts=[])
        with (patch.dict(config.stored, {'voicechat_enabled': True}), patch.object(hub, 'sight', None),
              patch('core.brain.voicechat.respond', return_value=('A little smug.', (b'wav', .8))) as native,
              patch('core.brain.llm.chat', return_value='{"v":"n","say":"It lowers the freezing point.","end":false}') as agent):
            self.assertEqual(brain.reply(text, source, stream=stream), 'A little smug.')
            self.assertIs(native.call_args.args[0], audio)
            self.assertEqual(brain.native_audio, (b'wav', .8))
            self.assertEqual(brain.reply('Ask Qwen to explain how salt melts ice.', source, stream=stream),
                             'It lowers the freezing point.')
            turn = agent.call_args.args[0][-1]['content']
            self.assertTrue(turn.endswith('\nexplain how salt melts ice.'), turn)
            # The per-turn notes ride on the message, so the system prompt stays the same turn to turn.
            self.assertTrue(turn.startswith('[Turn notes'), turn)
            native.assert_called_once()

    def test_volume_attenuates_speech_and_cues(self):
        samples = np.ones(240, dtype=np.float32) * 0.5
        with patch.object(config, 'get', return_value=100):
            loud, _ = voice.encode(samples)
        with patch.object(config, 'get', return_value=40):
            quiet, _ = voice.encode(samples)
        with wave.open(io.BytesIO(loud), 'rb') as a, wave.open(io.BytesIO(quiet), 'rb') as b:
            peak = lambda stream: np.frombuffer(stream.readframes(stream.getnframes()), '<i2').max()
            full, reduced = peak(a), peak(b)
            self.assertGreater(reduced, 0)
            self.assertLess(reduced, full / 2)

    def test_model_closure_does_not_rearm_the_mic_or_play_a_listening_cue(self):
        brain = Brain()
        with (patch.object(hub, 'accepts', return_value=True), patch.object(voice, 'say') as say,
              patch('core.brain.llm.chat', return_value='{"say":"Take care.","turn":"end","delivery":"warm"}')):
            brain.start()
            self.assertTrue(brain.submit("Hey BITCH, that answers it. Appreciate it.", 'desk'))
            deadline = time.monotonic() + 2
            while brain.busy.is_set() and time.monotonic() < deadline:
                time.sleep(.005)
            self.assertFalse(brain.busy.is_set())
            say.assert_called_once_with('Take care.', brain.hush, ready_cue=False, delivery='warm')
            self.assertEqual(brain.followup_seconds(), 0)
            self.assertFalse(brain.addressed("Let's go to the store", 'desk', time.monotonic()))
            # The thread is kept, so "Hey BITCH, one more thing" a minute later still has context.
            self.assertEqual(len(brain.history[('desk', None)]), 2)
            brain.history_at[('desk', None)] -= 901
            brain.clear_conversation('desk')
            self.assertFalse(brain.history)

    def test_in_a_group_a_line_for_someone_else_gets_no_reply_but_is_remembered(self):
        from core import llm
        llm.last_tokens.clear()   # a sure "them" (no doubt reported)
        brain = Brain()
        brain.accepted_wake = False
        view = Mock(in_view=Mock(return_value={'names': ['Brandon'], 'others': 1}),
                    current_scene=Mock(return_value=(None, None)), face_to_learn=Mock(return_value=None))
        with (patch.object(hub, 'sight', view),
              patch('core.brain.llm.chat', return_value='{"to":"them","v":"n","say":"","end":false}') as chat):
            # Calling on someone by name or family word is never for BITCH; no need to ask the model.
            self.assertEqual(brain.reply('Mom, did you feed the dog?', 'desk'), '')
            chat.assert_not_called()
            # Anything else, the model decides first and says nothing when it was for someone else.
            self.assertEqual(brain.reply('Can you pass me the salt?', 'desk'), '')
            schema = chat.call_args.kwargs['schema']
            self.assertEqual(next(iter(schema['properties'])), 'to')
            self.assertEqual(schema['required'][0], 'to')
        brain.accepted_wake = True
        with (patch.object(hub, 'sight', view),
              patch('core.brain.llm.chat', return_value='{"v":"p","say":"He did not.","end":false}') as chat):
            self.assertEqual(brain.reply('Did he?', 'desk'), 'He did not.')
            self.assertNotIn('to', chat.call_args.kwargs['schema']['properties'])
            self.assertIn('feed the dog', chat.call_args.args[0][-1]['content'])
        # Even without a camera, calling on someone by name is never for BITCH.
        brain.accepted_wake = False
        with (patch.object(hub, 'sight', None), patch('core.brain.llm.chat') as chat):
            self.assertEqual(brain.reply('Dad, can you grab the door?', 'desk'), '')
            chat.assert_not_called()
        # Alone in the room, a follow-up never asks who it was for.
        brain.accepted_wake = False
        with (patch.object(hub, 'sight', Mock(in_view=Mock(return_value={'names': ['Brandon'], 'others': 0}),
                                              current_scene=Mock(return_value=(None, None)),
                                              face_to_learn=Mock(return_value=None))),
              patch('core.brain.llm.chat', return_value='{"v":"n","say":"Sure.","end":false}') as chat):
            brain.reply('And tomorrow?', 'desk')
            self.assertNotIn('to', chat.call_args.kwargs['schema']['properties'])

    def test_bitch_never_stops_for_its_own_echo(self):
        brain = Brain()
        brain.spoken_reply = 'Alright, picture this. A small robot named Cog lived in a kitchen full of copper pots.'
        with patch.object(brain, 'can_interrupt', return_value=True), patch.object(brain, 'yield_turn', return_value=True) as yields:
            # Its own words coming back, mangled by the recognizer, loudly: not an interruption.
            self.assertFalse(brain.interrupt('desk', 'A small robot named cog lived in the kitchen', strong=True))
            self.assertFalse(brain.interrupt('desk', 'uh', strong=True))
            yields.assert_not_called()
            # A person talking over it: stop.
            self.assertTrue(brain.interrupt('desk', 'Wait, make it about painting instead', strong=True))
        # BITCH's "Let me check." heard back is dropped, and a "Yeah?" lead-in is trimmed.
        from core.brain import sounds_like_own_words, strip_playback
        self.assertTrue(sounds_like_own_words('Let check.', ['Let me check.']))
        self.assertTrue(sounds_like_own_words(
            'Tomorrow and the crescent is warm.',
            ["Alright, got it — tomorrow in La Crescenta's warm and mostly sunny, high around 82."],
        ))
        self.assertFalse(sounds_like_own_words(
            'What about Sunday?',
            ["Alright, got it — tomorrow in La Crescenta's warm and mostly sunny, high around 82."],
        ))
        self.assertFalse(sounds_like_own_words('Can you check the weather in Tokyo?', ['Let me check.']))
        self.assertEqual(strip_playback("Yeah. Um, what's the weather like tomorrow?", 'Yeah?'),
                         "Um, what's the weather like tomorrow?")

    def test_a_hesitant_for_someone_else_still_gets_an_answer(self):
        from core import llm
        brain = Brain()
        brain.accepted_wake = False
        room = Mock(in_view=Mock(return_value={'names': ['Brandon'], 'others': 2}),
                    current_scene=Mock(return_value=(None, None)), face_to_learn=Mock(return_value=None))
        replies = iter(['{"to":"them","v":"n","say":"","end":false}', '{"v":"n","say":"Nine.","end":false}'])

        def unsure(*args, **kwargs):
            # The model wrote "them", but only 55% to 45% over "me".
            llm.last_tokens[:] = [('{"to":"', {'{"to":"': 1.}), ('them', {'them': .55, 'me': .45})]
            return next(replies)
        with patch.object(hub, 'sight', room), patch('core.brain.llm.chat', side_effect=unsure) as chat:
            self.assertEqual(brain.reply('Thirty-six over four?', 'desk'), 'Nine.')
            self.assertTrue(chat.call_args_list[0].kwargs['logprobs'])
            self.assertNotIn('to', chat.call_args_list[1].kwargs['schema']['properties'])
        self.assertAlmostEqual(llm.choice_confidence('to', 'them'), .55)

    def test_talk_over_transcript_drops_bitchs_own_words_from_the_front(self):
        from core.brain import strip_playback
        spoken = 'Alright, picture this. A small robot named Cog lived in a studio.'
        self.assertEqual(strip_playback('Alright, picture this. A small robot. Wait, make it about painting.', spoken),
                         'Wait, make it about painting.')
        self.assertEqual(strip_playback('Wait, make it about painting.', spoken), 'Wait, make it about painting.')
        # The recognizer mangles the echo; everything before "wait" still goes.
        cooking = "Alright, gather 'round. Once there was a little robot who decided cooking was a mystery."
        self.assertEqual(strip_playback("All right, gather round. One thing I'm going to do is. Wait, actually, make it "
                                        "about painting.", cooking), 'Wait, actually, make it about painting.')
        self.assertEqual(strip_playback('A small room button. Wait, make it about painting.', spoken),
                         'Wait, make it about painting.')
        # Their own words before "actually" stay.
        self.assertEqual(strip_playback('I want a different one. Actually make it about painting.', spoken),
                         'I want a different one. Actually make it about painting.')
        # All of it was BITCH's words: leave it alone (the echo check handles that case).
        self.assertEqual(strip_playback('A small robot named Cog', spoken), 'A small robot named Cog')

    def test_eyes_stay_on_the_person_bitch_is_talking_with(self):
        attention = Attention()
        boxes = [(.1, .3, .12, .16), (.6, .3, .2, .26)]
        attention.update(boxes, 0.)
        visible, focus = attention.update(boxes, .5)
        names = dict(zip(sorted(visible), ['Emma', 'Brandon']))
        for key, name in names.items():
            attention.people[key]['name'] = name
        emma = next(key for key, name in names.items() if name == 'Emma')
        attention.speaker = ('Emma', 100.)
        for step in range(40):
            _, focus = attention.update(boxes, 1. + step * .5)
            self.assertEqual(focus, emma)

    def test_tools_do_real_work_and_failures_are_never_confirmed(self):
        from core import tools
        tools.save_lists({})
        context = {'source': 'desk', 'speaker': 'Brandon'}
        self.assertIn('milk', tools.run('list_add', {'list_add_list': 'the list', 'list_add_items': ['milk', 'Eggs']}, context))
        self.assertEqual(tools.load_lists(), {'shopping': ['milk', 'Eggs']})
        self.assertIn('eggs', tools.run('list_remove', {'list_remove_list': 'the', 'list_remove_items': ['eggs']}, context).lower())
        self.assertIn('milk', tools.run('list_read', {'list_read_list': ''}, context))
        with patch.object(tools.timers, 'ring'):
            self.assertTrue(tools.run('timer', {'timer_seconds': 90, 'timer_label': 'tea'}, context).startswith('Timer set'))
            self.assertIn('tea', tools.run('check_timers', {}, context))
            self.assertTrue(tools.run('timer', {'timer_seconds': 0, 'timer_label': ''}, context).startswith('FAILED'))
            self.assertIn('Canceled 1', tools.run('cancel_timer', {'cancel_timer_label': 'tea'}, context))
        with patch.dict(config.stored, {'home_place': None}):
            self.assertIn('home location is not set', tools.run('weather', {'weather_place': '', 'weather_day': 'now'}, context))
        # A failed action tool: the model's confirmation is replaced by an honest answer.
        brain = Brain()
        replies = iter(['{"do":"timer","timer_seconds":0,"timer_label":"","v":"n","say":"Timer set.","end":false}',
                        '{"v":"n","say":"How long should it be?","end":false}'])
        with patch.object(hub, 'sight', None), patch('core.brain.llm.chat', side_effect=lambda *a, **k: next(replies)) as chat:
            self.assertEqual(brain.reply('Set a timer please.', 'desk'), 'How long should it be?')
            self.assertIn('timer tool couldn’t answer', chat.call_args.args[0][-1]['content'])
        # Weather fields come before say, so the facts are fetched before any words.
        robot = SimpleNamespace(handoff=True, motion_enabled=True, show_active=False, online=True)
        actions, extra, _ = brain.available_actions('Will it rain tomorrow?', None, False)
        self.assertIn('weather', actions)
        self.assertIn('weather_place', extra)

    def test_the_chat_model_is_never_loaded_twice(self):
        from core import llm
        # BITCH's own server holds the chat model. If it's down, Ollama must not load a second copy.
        with (patch.dict(config.stored, {'llm_server': True}), patch.object(llm, 'served', return_value=False),
              patch.object(llm, 'server_binary', return_value='/bin/true'),
              patch.object(llm, 'model_files', return_value=(Path('/x.gguf'), None)),
              patch.object(llm, 'start_server'), patch.object(llm, 'ollama_chat') as ollama):
            with self.assertRaises(OSError):
                llm.chat([{'role': 'user', 'content': 'Hi'}])
            ollama.assert_not_called()

    def test_deep_sleep_frees_the_brain_and_wakes_on_its_name(self):
        from core import power as P
        from core.brain import Brain
        # What counts as "go to deep sleep", and for how long.
        self.assertAlmostEqual(P.asked_to_sleep('take a break for two hours'), 7200, delta=5)
        self.assertAlmostEqual(P.asked_to_sleep('power down for 30 minutes'), 1800, delta=5)
        self.assertEqual(P.asked_to_sleep('take five'), 300)
        self.assertEqual(P.asked_to_sleep('free up some memory'), 0)
        self.assertEqual(P.asked_to_sleep("I'm about to render a video, can you take a break?"), 0)
        for other in ('take a picture', "I'm going to take a nap", 'rest of the code works', 'what time is it'):
            self.assertIsNone(P.asked_to_sleep(other), other)
        power = P.Power()
        with (patch('core.llm.stop_server') as stop, patch('core.voice.unload') as unload,
              patch('core.rhythm.rhythm.sleep_now'), patch.object(hub, 'note')):
            power.sleep(600)
        stop.assert_called_once()
        unload.assert_called_once()
        self.assertTrue(power.sleeping)
        self.assertGreater(power.until, time.time() + 590)
        # While asleep, nothing can quietly reload the brain behind its back.
        from core import llm
        with patch.object(P, 'power', power), patch('core.power.power', power):
            self.assertFalse(llm.start_server())
        # Its name (or "wake up") wakes it; the brain says the request, it loads, then answers.
        with (patch.object(power, 'room_for_brain', return_value=True), patch('core.llm.start_server', return_value=True),
              patch('core.voice.warm'), patch('core.voice.warmed') as warmed, patch('core.rhythm.rhythm.wake_now'),
              patch('core.voice.earcon'), patch('core.voice.say_recorded'), patch.object(hub, 'note')):
            warmed.wait.return_value = True
            self.assertTrue(power.wake_with_words('test'))
        self.assertFalse(power.sleeping)
        # No room: it stays asleep and says why instead of crashing the Mac.
        with (patch('core.llm.stop_server'), patch('core.voice.unload'), patch('core.rhythm.rhythm.sleep_now'),
              patch.object(hub, 'note')):
            power.sleep(0)
        with (patch.object(power, 'room_for_brain', return_value=False), patch('core.voice.earcon'),
              patch('core.voice.say_recorded') as said, patch.object(hub, 'note'), patch.object(power.ready, 'wait', return_value=False)):
            self.assertFalse(power.wake_with_words('test'))
            said.assert_called_with('cant_wake', None)
        self.assertTrue(power.sleeping)
        # "Go to sleep" is answered, then deep sleep starts after the goodbye.
        brain = Brain()
        self.assertIn('taking a break', brain.reply('take a break for an hour', 'desk'))
        self.assertAlmostEqual(brain.pending_sleep, 3600, delta=5)

    def test_new_question_overrides_model_closure(self):
        brain = Brain()
        with patch('core.brain.llm.chat', return_value='{"say":"Yes.","turn":"end","delivery":"neutral"}'):
            self.assertEqual(brain.reply('Thanks. One more thing, does that work on the Mac?', 'desk'), 'Yes.')
        self.assertFalse(brain.close_turn)

    def test_conversation_grounds_object_handling_and_drops_model_parroting(self):
        brain = Brain()
        with patch('core.brain.llm.chat') as generate:
            self.assertIn('don’t have hands', brain.reply('Did you pick up the mug?', 'desk'))
            generate.assert_not_called()
            generate.return_value = '{"say":"What did you just say?","turn":"continue"}'
            self.assertEqual(brain.reply('What did you just say?', 'desk'), 'I lost my train of thought. Say that again?')

    def test_streaming_phrases_read_escaped_spoken_words_and_skip_the_rest(self):
        from core.streaming import Phrases

        phrases = Phrases('Tell me a fact about water.')
        partial = '{"delivery":"warm","performance":"none","say":"Water moves through rivers and clouds. It'
        self.assertEqual(phrases.feed(partial), (['Water moves through rivers and clouds.'],
                                               {'delivery': 'warm', 'performance': 'none'}))
        self.assertEqual(phrases.feed(partial + r' also freezes at zero\u002e","turn":"continue"}')[0],
                         ['It also freezes at zero.'])

    def test_compact_turn_streams_expression_before_the_closure_field(self):
        brain = Brain()
        stream = SimpleNamespace(parts=[])
        stream.offer = lambda phrase, delivery, **kwargs: stream.parts.append((phrase, delivery))
        partial = '{"v":"a","say":"Oh, come on! A fern beat me.'

        def generate(messages, *, schema, model, on_delta, stop, temperature, max_tokens=160, logprobs=False):
            self.assertEqual(schema['required'], ['v', 'say', 'end'])
            on_delta(partial)
            self.assertEqual(stream.parts, [('Oh, come on!', 'emphatic')])
            return partial + '","end":false}'

        with patch('core.brain.llm.chat', side_effect=generate):
            self.assertEqual(brain.reply('A plant won the staring contest.', 'desk', stream=stream),
                             'Oh, come on! A fern beat me.')
        self.assertEqual(brain.performance, 'annoyed')
        self.assertFalse(brain.close_turn)

    def test_model_can_look_through_the_camera_once_and_then_answers_from_the_frame(self):
        brain = Brain()
        calls = []

        def generate(messages, **kwargs):
            calls.append((kwargs['schema'], messages[-1].get('images')))
            if len(calls) == 1:
                return '{"do":"look","v":"n","say":"Let me see.","end":false}'
            return '{"delivery":"neutral","performance":"none","say":"A red mug.","turn":"continue","remember":"","show":"none"}'

        sight = SimpleNamespace(current_scene=lambda: (b'jpeg', 1))
        with patch.object(hub, 'sight', sight), patch('core.brain.llm.chat', side_effect=generate):
            self.assertEqual(brain.reply('Guess what this thing is.', 'desk'), 'A red mug.')
        self.assertEqual(len(calls), 2)
        self.assertIn('look', calls[0][0]['properties']['do']['enum'])
        self.assertNotIn('do', calls[1][0]['properties'])
        self.assertTrue(calls[1][1])

    def test_people_are_introduced_and_forgotten_in_conversation(self):
        from core.people import people

        brain = Brain()
        brain.turn_audio = np.zeros(16000, np.float32)
        sight = SimpleNamespace(face_to_learn=lambda stranger: ('cam', 7 if stranger else 3, None))
        learned = []
        with (patch.object(hub, 'sight', sight), patch.object(people, 'profiles', {}),
              patch.object(people, 'learn', side_effect=lambda name, **kwargs: learned.append((name, kwargs)))):
            answer, note = brain.meet("Hi, I'm Sam.", 'desk')
            self.assertIsNone(answer)
            self.assertIn('Sam', note)
            self.assertEqual((brain.speaker, brain.speaker_evidence), ('Sam', 'introduced'))
            self.assertEqual(learned[-1][1]['face'], ('cam', 3))
            self.assertIsNotNone(learned[-1][1]['first'])
            answer, note = brain.meet('This is my friend Alex.', 'desk')
            self.assertIn('Alex', note)
            self.assertEqual(learned[-1][1]['face'], ('cam', 7))
            self.assertIsNone(learned[-1][1]['first'])
            self.assertEqual(brain.speaker, 'Sam')
            self.assertEqual(brain.meet("I'm tired.", 'desk'), (None, None))
            with patch.object(people, 'forget') as forget:
                self.assertIn('forgotten you, Sam', brain.meet('Forget me.', 'desk')[0])
                forget.assert_called_once_with('Sam', None)
            self.assertIsNone(brain.speaker)

    def test_app_state_reports_live_captions_company_and_people(self):
        from core import server

        brain = Brain()
        brain.busy.set()
        brain.speaker, brain.speaker_evidence, brain.spoken_reply = 'Sam', 'voice', 'Hello there.'
        hearing = SimpleNamespace(phase=lambda: None, activity_at=0, ready=True)
        with (patch.object(hub, 'brain', brain), patch.object(hub, 'hearing', hearing), patch.object(hub, 'sight', None),
              patch.object(hub, 'status', 'Speaking'), patch.object(server, 'authorize', return_value='local')):
            data = server.state(None)
        self.assertEqual(data['speaking'], 'Hello there.')
        self.assertEqual(data['company'], {'name': 'Sam', 'by': 'voice'})
        self.assertIn('learning', data['people'])

    def test_actions_are_offered_only_when_the_request_calls_for_them(self):
        brain = Brain()
        robot = SimpleNamespace(shows=True, motion_enabled=True, show_active=False, handoff=True)
        # Substantive / informational questions and briefings route through lookup; robot banter stays local.
        self.assertIn('lookup', brain.available_actions("What's the square root of 144?", robot, False)[0])
        self.assertIn('lookup', brain.available_actions('Give me a morning briefing.', robot, False)[0])
        self.assertEqual(brain.available_actions('How are you feeling today?', robot, False)[0], ['none'])
        self.assertIn('dance', brain.available_actions('Can you bust a move?', robot, False)[0])
        self.assertNotIn('lookup', brain.available_actions('Do you like your voice?', robot, False)[0])
        self.assertIn('lookup', brain.available_actions('Get ChatGPT to plan my week.', robot, False)[0])

    def test_streamed_phrases_carry_mood_changes_without_reading_codes_aloud(self):
        from core.streaming import Phrases

        phrases = Phrases('How are you feeling?')
        parts, _ = phrases.feed('{"v":"a","say":"Oh, come on! [p] Fine, you win.","end":false}')
        self.assertEqual(parts, ['Oh, come on!', 'Fine, you win.'])
        self.assertEqual(phrases.styles, [None, 'p'])

    def test_streaming_reply_can_stop_before_playing_a_queued_phrase(self):
        import threading

        stop = threading.Event()
        spoken = []
        stream = voice.ReplyStream(stop, lambda: None, spoken.append)
        with patch.object(voice, 'render', return_value=(b'wav', 1.0)), patch.object(
                voice, 'play', side_effect=lambda *args, **kwargs: stop.set()):
            stream.offer('First sentence.', 'neutral')
            stream.offer('Second sentence.', 'warm')
            stream.close()
        self.assertEqual(spoken, ['First sentence.'])

    def test_ready_sentences_play_as_one_clip_without_synthesizer_padding(self):
        import threading

        padded = np.r_[np.zeros(9600), np.sin(np.arange(24000) * .1), np.zeros(12000)].astype(np.float32)
        trimmed = voice.trim(padded, 24000)
        self.assertLess(len(trimmed) / 24000, 1.2)
        self.assertGreater(len(trimmed) / 24000, 1.)
        sentence = voice.encode(trimmed)
        gate, plays, spoken = threading.Event(), [], []

        def speaker(wav, duration, stop, **kwargs):
            plays.append((duration, kwargs['delivery']))
            gate.wait(2)

        stream = voice.ReplyStream(threading.Event(), lambda: None, spoken.append)
        with patch.object(voice, 'render', return_value=sentence), patch.object(voice, 'play', side_effect=speaker):
            stream.offer('One.', 'neutral')
            while not plays:
                time.sleep(.01)
            for phrase in ('Two.', 'Three.'):
                stream.offer(phrase, 'neutral')
            stream.offer('Four.', 'warm')
            time.sleep(.1)
            gate.set()
            stream.close()
        self.assertEqual(spoken, ['One.', 'Two.', 'Three.', 'Four.'])
        self.assertEqual([delivery for _, delivery in plays], ['neutral', 'neutral', 'warm'])
        self.assertAlmostEqual(plays[1][0], 2 * sentence[1] + .16, places=2)

    def test_a_short_opening_sentence_streams_by_itself(self):
        from core.streaming import Phrases

        self.assertEqual(Phrases('What is your favorite color?').feed('{"v":"w","say":"Yellow. It')[0], ['Yellow.'])
        self.assertEqual(Phrases('Yes I think so too').feed('{"v":"n","say":"Yes. Me')[0], ['Yes.'])

    def test_a_finished_sounding_preview_ends_the_turn_but_a_trailing_one_waits(self):
        from core.hearing import sounds_finished

        for text in ('Hey BITCH, what time is it?', 'Tell me a joke.', 'Yes.', 'I like that.'):
            self.assertTrue(sounds_finished(text), text)
        for text in ('Hey BITCH.', 'Hey BITCH, I was thinking and.', 'So the thing is,', 'Well...', 'Can you', ''):
            self.assertFalse(sounds_finished(text), text)
        # Parakeet often drops the final full stop: the words decide.
        for text in ("Hey bitch, I'm back", 'Cool thanks', 'What time is it',
                     'Turn the lights on', 'Not really', 'Yes I can', "No I'm not", 'Where are we at'):
            self.assertTrue(sounds_finished(text), text)
        for text in ('So can you', 'I was thinking about', 'What do you think about', 'Well, I mean', 'You know'):
            self.assertFalse(sounds_finished(text), text)

    def test_hallucination_loops_and_high_compression_whisper_segments_are_dropped(self):
        from core.hearing import is_hallucination, WAKE_HINT

        self.assertTrue(is_hallucination('BITCH. ' * 50))
        self.assertTrue(is_hallucination('Hey BITCH. Hey BITCH. Hey BITCH. Hey BITCH.'))
        self.assertTrue(is_hallucination(WAKE_HINT))
        self.assertFalse(is_hallucination('Hey BITCH, what is the weather today?'))
        self.assertFalse(is_hallucination('Hey BITCH.'))
        fake_whisper = SimpleNamespace(transcribe=lambda *a, **k: {
            'segments': [
                {'text': 'BITCH. ' * 40, 'no_speech_prob': 0.1, 'avg_logprob': -0.08, 'compression_ratio': 6.5},
            ],
        })
        self.assertEqual(Hearing.transcribe(fake_whisper, np.zeros(16000, np.float32)), '')

    def test_pending_lookup_questions_report_status_without_restarting_search(self):
        from core import helper

        brain = Brain()
        robot = SimpleNamespace(macro=Mock(return_value=True), handoff=True, auto_handoff=False,
                                shows=False, motion_enabled=False, show_active=False)
        active = {'id': 'w99', 'request': "What's the weather in La Crescenta tomorrow?", 'state': 'working',
                  'started': time.time() - 12, 'explicit': False, 'answer': ''}
        with patch.object(helper, 'tasks', [active]), patch.object(hub, 'get', return_value=robot):
            self.assertEqual(helper.match_active('Have you found the weather yet?')['id'], 'w99')
            self.assertEqual(helper.match_active('Are you still searching?')['id'], 'w99')
            self.assertIsNone(helper.match_active('What is the capital of France?'))
            # Should NOT offer lookup or weather tool when asking about the active weather lookup.
            actions, _, _ = brain.available_actions('Have you found the weather yet?', robot, False)
            self.assertNotIn('lookup', actions)
            self.assertNotIn('weather', actions)
            # Duplicate topic in helper.start() refuses to start a second search.
            dup = helper.start(brain, 'desk', 'Brandon', 'Check the weather in La Crescenta', user_text='Weather in La Crescenta?')
            self.assertIn('still looking', dup.lower())
            robot.macro.assert_not_called()
            # Asking about status passes active lookup info to the brain without offering lookup.
            captured = []
            with patch.object(hub, 'sight', None), patch('core.brain.llm.chat', side_effect=lambda msgs, **kw: (
                    captured.append((msgs[-1]['content'], kw['schema'])),
                    '{"v":"w","say":"Still checking on the weather, almost done.","end":false}')[1]):
                reply = brain.reply('Have you found the weather yet?', 'desk')
            self.assertIn('Still checking', reply)
            self.assertIn('ALREADY sent out', captured[0][0])
            self.assertNotIn('do', captured[0][1]['properties'])
        # If the weather lookup already finished and is sitting in ready_updates, asking "How's the weather search going?"
        # delivers the finished answer in one turn instead of starting a duplicate lookup.
        ready_brain = Brain()
        ready_brain.ready_updates.append({
            'id': 'w99', 'source': 'desk', 'request': "Um what's the weather looking like tomorrow?",
            'answer': 'Tomorrow in La Crescenta will be sunny with a high of 83.', 'explicit': False,
            'turn_mark': 1, 'moved_on': True, 'waited': 15.7, 'delivered': False, 'in_flight': False,
            'created': time.monotonic(),
        })
        captured.clear()
        with (patch.object(helper, 'tasks', []), patch.object(hub, 'get', return_value=robot),
              patch.object(hub, 'sight', None),
              patch('core.brain.llm.chat', side_effect=lambda msgs, **kw: (
                  captured.append((msgs[-1]['content'], kw['schema'])),
                  '{"v":"w","say":"Just got it back — sunny tomorrow with a high of 83.","end":false}')[1])):
            reply = ready_brain.reply("Well, I mean How's the weather search going?", 'desk')
        self.assertIn('83', reply)
        self.assertNotIn('do', captured[0][1]['properties'])
        self.assertEqual(ready_brain.ready_updates, [])
        # If the model ignores a woven background update while answering small talk, keep it queued (never drop it).
        ignored_brain = Brain()
        ignored_brain.ready_updates.append({
            'id': 'em1', 'source': 'desk', 'request': 'Can you check if I had any emails?',
            'answer': 'You received five emails in your Gmail inbox.', 'explicit': False,
            'turn_mark': 1, 'moved_on': True, 'waited': 21.0, 'delivered': False, 'in_flight': False,
            'created': time.monotonic(),
        })
        with (patch.object(helper, 'tasks', []), patch.object(hub, 'get', return_value=robot),
              patch.object(hub, 'sight', None),
              patch('core.brain.llm.chat', return_value='{"v":"n","say":"Quiet day so far, just hanging out.","end":false}')):
            ignored_brain.reply("How's your day been?", 'desk')
        self.assertEqual(len(ignored_brain.ready_updates), 1)
        self.assertFalse(ignored_brain.ready_updates[0]['delivered'])
        # Phonetic mishears ("searchers") and past checks ("didn't I ask about emails earlier?") match status checks.
        self.assertTrue(helper.is_status_check('How are the searches going?'))
        self.assertTrue(helper.is_status_check("Uh my day's been alright. I asked you how the searchers were going."))
        self.assertTrue(helper.is_status_check("Okay. Um, didn't I ask you about emails earlier?"))

    def test_asking_about_performances_answers_without_starting_a_show(self):
        brain = Brain()
        robot = SimpleNamespace(shows=True, motion_enabled=True, show_active=False, handoff=False)
        for question in ('What performances can you do?', 'What shows do you have?', 'Tell me about your routines'):
            actions, _, lines = brain.available_actions(question, robot, False)
            self.assertEqual(actions, ['none'], question)
            self.assertTrue(any('without starting one' in line for line in lines), question)
            self.assertIsNone(brain.performance_reply(question))

    def test_stopping_a_performance_works_with_natural_phrases(self):
        from core.brain import is_stop_show

        for phrase in ('Stop', 'Stop performing', 'Stop dancing', 'Hey BITCH, stop performing!',
                       'Okay stop the show', 'Cut the music', "That's enough"):
            self.assertTrue(is_stop_show(phrase), phrase)
        self.assertFalse(is_stop_show('Tell me a story'))
        brain = Brain()
        robot = SimpleNamespace(show_active=True, hush=Mock(return_value=True))
        with patch.object(hub, 'get', return_value=robot), patch.object(hub, 'accepts', return_value=True):
            self.assertTrue(brain.addressed('Stop performing', 'desk', time.monotonic()))
            self.assertEqual(brain.performance_reply('Stop performing'), 'Curtain.')
            robot.hush.assert_called_once()
            robot.show_active = True
            self.assertTrue(brain.stop_performance('desk'))
            self.assertFalse(robot.show_active)
            self.assertGreater(brain.followup_seconds(), 0)

    def test_hold_for_more_keeps_user_message_visible_and_resumes_if_empty(self):
        brain = Brain()
        with patch.object(hub, 'messages', [{'role': 'user', 'text': 'Hey how is it going', 'at': time.time()}]):
            brain.active_source = 'desk'
            brain.pending_text = 'Hey how is it going'
            brain.busy.set()
            with patch.object(hub, 'status', 'Thinking'):
                self.assertTrue(brain.hold_for_more('desk'))
            # User message stays visible instead of popping and fading out.
            self.assertEqual(len(hub.messages), 1)
            self.assertEqual(hub.messages[-1]['text'], 'Hey how is it going')
            # If the continuation clip turns out empty, resume_continuation restores the original turn.
            brain.busy.clear()
            self.assertTrue(brain.resume_continuation('desk'))
            self.assertEqual(brain.requests.get_nowait(), ('Hey how is it going', 'desk'))

    def test_pi_cloud_brain_streams_sentences_and_parses_mood_and_actions(self):
        brain = Brain()
        offered = []
        stream = SimpleNamespace(parts=[], offer=lambda text, delivery, **kw: offered.append((text, delivery, kw)))

        def fake_chat_stream(prompt, *, provider, reset, speaker=None, image=None, on_delta=None, stop=None):
            self.assertEqual(provider, 'chatgpt')
            self.assertTrue(reset)
            self.assertIsNone(image)
            on_delta('[p] First sentence here.')
            on_delta('[p] First sentence here. Second one too. [MEM: I love matcha lattes]')
            return '[p] First sentence here. Second one too. [MEM: I love matcha lattes]'

        robot = SimpleNamespace(online=True, cloud_chat=True, shows=True, motion_enabled=True, show_active=False,
                                chat_stream=fake_chat_stream)
        with (patch.dict(config.stored, {'brain_source': 'pi-chatgpt'}),
              patch.object(hub, 'get', return_value=robot), patch.object(hub, 'sight', None)):
            reply = brain.reply('Tell me something quick.', 'desk', stream=stream)
        self.assertEqual(reply, 'First sentence here. Second one too.')
        self.assertEqual(brain.delivery, 'playful')
        self.assertEqual([text for text, _, _ in offered], ['First sentence here.', 'Second one too.'])
        self.assertEqual(brain.cloud_primed, ('chatgpt', ('desk', None)))

    def test_pi_cloud_brain_handles_visual_queries_and_do_look(self):
        brain = Brain()
        calls = []
        fake_jpg = b'\xff\xd8\xff\xe0FAKEJPEG\xff\xd9'

        def fake_chat_stream(prompt, *, provider, reset, speaker=None, image=None, on_delta=None, stop=None):
            calls.append((prompt, image))
            if image is None:
                return '[DO:look]'
            return '[p] That is a bright red mug.'

        robot = SimpleNamespace(online=True, cloud_chat=True, shows=True, motion_enabled=True, show_active=False,
                                chat_stream=fake_chat_stream)
        sight = SimpleNamespace(current_scene=lambda: (fake_jpg, 1), has_frame=lambda: True)
        with (patch.dict(config.stored, {'brain_source': 'pi-chatgpt'}),
              patch.object(hub, 'get', return_value=robot), patch.object(hub, 'sight', sight)):
            # Direct visual question sends camera photo immediately on first call.
            reply = brain.reply('What am I holding?', 'desk')
            self.assertEqual(reply, 'That is a bright red mug.')
            self.assertEqual(calls[-1][1], fake_jpg)
            self.assertIn('Camera photo attached', calls[-1][0])
            self.assertIsNotNone(brain.last_visual)
            # Non-obviously visual prompt triggers [DO:look] -> grabs camera -> re-runs with photo attached.
            brain.last_visual = None
            calls.clear()
            reply2 = brain.reply('Guess what this thing is.', 'desk')
            self.assertEqual(reply2, 'That is a bright red mug.')
            self.assertEqual(len(calls), 2)
            self.assertIsNone(calls[0][1])
            self.assertEqual(calls[1][1], fake_jpg)
        # Missing camera returns friendly message without calling cloud.
        with (patch.dict(config.stored, {'brain_source': 'pi-chatgpt'}),
              patch.object(hub, 'get', return_value=robot), patch.object(hub, 'sight', None)):
            self.assertEqual(brain.reply('What am I holding?', 'desk'), 'I can’t see the camera right now.')

    def test_cloud_brain_archives_when_conversation_goes_quiet_and_describes_my_room_visually(self):
        from core.brain import VISUAL
        self.assertTrue(VISUAL.search('Um, can you describe my room for me?'))
        brain = Brain()
        archived = []
        robot = SimpleNamespace(archive_cloud=lambda prov: archived.append(prov))
        brain.cloud_primed = ('chatgpt', ('desk', None))
        brain.last_interaction = 100.
        with patch.object(hub, 'get', return_value=robot):
            brain.reflect(now=1000.)
            time.sleep(.05)
        self.assertEqual(archived, ['chatgpt'])
        self.assertIsNone(brain.cloud_primed)

    def test_pi_native_sqlite_memory_stores_dedups_and_recalls(self):
        import pi_memory

        with tempfile.TemporaryDirectory() as folder:
            with patch.object(pi_memory, 'PI_HOME', Path(folder)), patch.object(pi_memory, 'DB_PATH', Path(folder) / 'mem.db'), patch.object(pi_memory, '_db', None):
                self.assertTrue(pi_memory.remember('Brandon', 'I live in La Crescenta, California'))
                self.assertTrue(pi_memory.remember('Brandon', 'I live in La Crescenta California'))   # deduped
                self.assertTrue(pi_memory.remember('Brandon', 'I am building a cardboard desk robot named BITCH'))
                self.assertFalse(pi_memory.remember('Brandon', 'My password is secret123'))
                self.assertEqual(len(pi_memory.everything()), 2)
                ctx = pi_memory.context('Brandon', 'What is the weather where I live?')
                self.assertIn('La Crescenta', ctx)
                self.assertEqual(pi_memory.forget('Brandon', 'La Crescenta'), 1)
                self.assertEqual(len(pi_memory.everything()), 1)

    def test_interruption_opens_the_same_mic_and_rejects_playback_keyword(self):
        brain = Brain()
        brain.busy.set()
        brain.active_source = 'desk'
        brain.spoken_reply = 'Hold on to the rail.'
        with patch.object(hub, 'status', 'Speaking'), patch.object(hub, 'sight', None):
            self.assertFalse(brain.interrupt('desk', 'Hold on.'))
            self.assertFalse(brain.interrupt('other', 'Wait.'))
            self.assertTrue(brain.interrupt('desk', 'Wait. The blue one is mine.'))
            self.assertTrue(brain.hush.is_set())
            self.assertTrue(brain.addressed('The blue one is mine.', 'desk', time.monotonic()))
            self.assertFalse(brain.addressed('The blue one is mine.', 'other', time.monotonic()))

    def test_natural_barge_in_rejects_echo_and_accepts_a_correction(self):
        brain = Brain()
        brain.busy.set()
        brain.active_source = 'desk'
        brain.spoken_reply = 'The white one is on the shelf.'
        with patch.object(hub, 'status', 'Speaking'), patch.object(hub, 'sight', None):
            self.assertFalse(brain.interrupt('desk', 'The white one is on the shelf.'))
            self.assertTrue(brain.interrupt('desk', 'Actually the blue one is mine.'))

    def test_barge_in_rejects_inexact_playback_transcript(self):
        brain = Brain()
        brain.busy.set()
        brain.active_source = 'desk'
        brain.spoken_reply = "Actually, the blue mug I mentioned earlier is still on your bookshelf."
        with patch.object(hub, 'status', 'Speaking'), patch.object(hub, 'sight', None):
            self.assertFalse(brain.interrupt('desk', 'Actually, that blue mug is still on your book shelf.'))
            self.assertTrue(brain.interrupt('desk', 'Actually, could we change the subject?'))

    def test_barge_in_handles_delayed_playback_with_quiet_tail(self):
        from core import voice

        rng = np.random.default_rng(27)
        reference = rng.normal(0, 4000, 24000)
        echo = np.repeat(reference[4000:6200], 4) / 32000
        silence = np.zeros(2880)
        with patch.object(voice, 'echo_reference', (40., reference)):
            self.assertTrue(voice.is_echo(np.r_[echo, silence], 43.1))
            self.assertFalse(voice.is_echo(rng.normal(0, .15, 12000), 43.1))

    def test_interrupted_utterance_waits_for_reply_cleanup(self):
        import threading
        from core.hearing import Clip

        brain = Brain()
        hearing = Hearing()
        brain.interruption = True
        brain.busy.set()
        now = time.monotonic()
        clip = Clip('final', 'desk', brain.revision, now, now-2, now-1, np.zeros(100), interrupted=True)
        worker = threading.Timer(.08, brain.busy.clear)
        worker.start()
        with patch.object(hub, 'brain', brain), patch.object(hub, 'accepts', return_value=True):
            self.assertTrue(hearing.wait_for_interrupted_reply(clip))
            brain.revision += 1
            self.assertFalse(hearing.wait_for_interrupted_reply(clip))
        worker.join()

    def test_generated_routine_resolves_vision_and_rejects_unknown_actions(self):
        from core import skills

        bow = {'op': 'gesture', 'style': 'bow', 'seconds': 1.4, 'when': 'always'}
        chirp = {'op': 'chirp', 'style': 'tada', 'seconds': .6, 'when': 'person_visible'}
        self.assertEqual(len(skills.actions([bow, chirp], True)), 2)
        self.assertEqual(skills.actions([bow, chirp], None), [{k: v for k, v in bow.items() if k != 'when'}])
        with self.assertRaises(ValueError):
            skills.validate_plan([{**bow, 'style': 'raw pulse'}])

    def test_taught_phrase_mixes_speech_camera_and_authorized_motion_in_order(self):
        from core import skills

        brain = Brain()
        plan = [
            {'op': 'say', 'style': 'Good work.', 'seconds': 1., 'when': 'always'},
            {'op': 'look', 'style': 'finger', 'seconds': 2., 'when': 'always'},
            {'op': 'gesture', 'style': 'bow', 'seconds': 1., 'when': 'always'},
        ]
        output = []
        robot = SimpleNamespace(shows=True, motion_enabled=True, show_active=False,
                                show=lambda *args: output.append(('gesture', args[3][0]['style'])) or {'state': 'queued'},
                                show_status=lambda _: 'finished')
        with (patch.object(hub, 'get', return_value=robot), patch.object(hub, 'sight', None),
              patch.object(skills, 'draft', return_value=(plan, '')) as draft,
              patch.object(skills, 'save') as save, patch.object(voice, 'say', side_effect=lambda *a, **k: output.append(('say', a[0]))),
              patch.object(brain, 'skill_look', side_effect=lambda *a: output.append(('look', a[0])))):
            self.assertEqual(brain.reply('When I say victory lap, say good work, follow my finger, then bow.', 'desk'),
                             'Here goes victory lap.')
            draft.assert_called_once_with('say good work, follow my finger, then bow.')
            save.assert_called_once_with('victory lap', plan)
            brain.start_performance()
        self.assertEqual(output, [('say', 'Good work.'), ('look', 'finger'), ('gesture', 'bow')])

    def test_context_memory_keeps_preferences_and_drops_inference_and_sensitive_data(self):
        owner = 'Natural memory fixture'
        try:
            self.assertTrue(memory.remember_in_context(owner, 'I prefer black coffee.', 'I prefer black coffee'))
            self.assertFalse(memory.remember_in_context(owner, 'I am eating dinner.', 'I like steak'))
            self.assertFalse(memory.remember_in_context(owner, 'I prefer this password.', 'I prefer this password'))
            self.assertFalse(memory.remember_in_context(owner, 'I prefer black coffee.', 'I prefer lemon green tea'))
            self.assertEqual(memory.relevant(owner, 'How do I take my coffee?'), ['I prefer black coffee'])
        finally:
            memory.forget(owner, 'everything')

    def test_missing_personal_context_does_not_reach_the_model(self):
        brain = Brain()
        with patch('core.brain.llm.chat') as generate, patch.object(hub, 'sight', None):
            self.assertIn('don’t have that in my memory', brain.reply('What did I tell you yesterday about my dog?', 'desk'))
            self.assertIn('can’t see the camera', brain.reply('Who is standing behind me?', 'desk'))
            self.assertIn('didn’t move', brain.reply('Did you put that package in the closet?', 'desk'))
            generate.assert_not_called()

    def test_saved_notes_are_voice_scoped(self):
        brain = Brain()
        try:
            brain.speaker = 'Local memory fixture'
            brain.speaker_evidence = 'introduced'   # just saying a name doesn't unlock someone's memories
            self.assertIn('recognize', brain.reply('Remember that my bike is lime green.', 'desk'))
            brain.speaker_evidence = 'voice'
            self.assertEqual(brain.reply('Remember that my bike is lime green.', 'desk'), 'I’ll remember that.')
            self.assertIn('lime green', brain.reply('What do you remember?', 'desk'))
            self.assertFalse(memory.recall('Someone else'))
            self.assertEqual(brain.reply('Forget my bike.', 'desk'), 'I’ve forgotten it.')
            self.assertFalse(memory.recall(brain.speaker))
        finally:
            memory.forget('Local memory fixture', 'everything')

    def test_conversations_become_memories_that_come_back_later(self):
        brain = Brain()
        owner = 'Memory fixture'
        try:
            history = brain.history.setdefault(('desk', None), __import__('collections').deque(maxlen=24))
            history.extend([{'role': 'user', 'content': 'My exam is on Thursday.'}, {'role': 'assistant', 'content': 'Good luck.'},
                            {'role': 'user', 'content': 'It is about solid state transformers.'},
                            {'role': 'assistant', 'content': 'Fancy.'}])
            brain.history_owner[('desk', None)] = owner
            brain.history_at[('desk', None)] = 0.
            summary = json.dumps({'summary': 'Memory fixture has an exam on Thursday about solid state transformers.',
                                  'memorable': True, 'facts': [], 'debates': [], 'people': [], 'schedules': [],
                                  'status': {'quote': '', 'text': '', 'hours': 0}})
            with patch('core.brain.llm.chat', return_value=summary) as model:
                brain.reflect(now=1000.)
                brain.reflect(now=2000.)   # nothing new, nothing rewritten
            model.assert_called_once()
            memory.remember(owner, 'I prefer black coffee')
            context = memory.context(owner, 'When is my exam again?')
            self.assertIn('black coffee', context)
            self.assertIn('exam on Thursday', context)
            self.assertIn('Earlier conversations', context)
            self.assertIsNone(memory.context(None, 'anything'))
        finally:
            memory.forget(owner, 'everything')
            for row in memory.everything():
                if row['about'] == owner:
                    memory.delete(row['id'])

    def test_first_turn_distinguishes_face_and_voice_evidence(self):
        brain = Brain()
        self.assertTrue(brain.submit('Hey BITCH, do you recognize my voice?', 'desk', face='Sample'))
        self.assertEqual(brain.reply('Do you recognize my voice?', 'desk'),
                         'I see you, Sample. Give me another sentence to check your voice.')
        brain.busy.clear()
        brain.requests.get_nowait()
        brain.followup = ('desk', time.monotonic() + 3)
        self.assertTrue(brain.submit('Can you recognize my voice now?', 'desk', name='Sample'))
        self.assertEqual(brain.reply('Can you recognize my voice now?', 'desk'),
                         'Yeah, I recognize your voice, Sample.')

    def test_bluetooth_preroll_preserves_the_entire_audible_cue(self):
        pcm = np.asarray([20, 10, -30, -40], dtype='<i2').tobytes()
        with patch.object(config, 'get', return_value=50):
            audio, duration = voice.preroll(pcm)
        self.assertGreaterEqual(duration, 2.)
        self.assertTrue(any(audio[:-len(pcm)]))
        self.assertEqual(audio[-len(pcm):], pcm)

    def test_syllable_track_leaves_spaces_and_gives_signed_nod(self):
        signal = np.zeros(voice.SR, dtype='<i2')
        signal[4800:7680] = (np.sin(np.arange(2880)*.08) * 6000).astype('<i2')
        signal[14400:17280] = signal[4800:7680]
        energy, nods = voice.motion_track(signal.tobytes())
        self.assertEqual(energy[0], 0)
        self.assertEqual(energy[-1], 0)
        self.assertGreater(energy.max(), .7)
        self.assertGreater(nods.max(), .5)
        self.assertLess(nods.min(), -.7)

    def test_voice_keeps_a_valid_mono_wav_and_intelligible_speed(self):
        samples = np.sin(2 * np.pi * 440 * np.arange(24000) / 24000)
        with patch.object(voice, 'synthesize', return_value=(samples, 24000)):
            data, duration = voice.render('Hello.')
        self.assertAlmostEqual(duration, 1 / 1.035, places=3)   # the backup voice gets the old 3.5% lift
        with patch.object(voice, 'synthesize', return_value=(samples, 24000)), patch.object(voice, 'lift', return_value=1.):
            _, duration = voice.render('Hello.')
        self.assertAlmostEqual(duration, 1., places=3)          # BITCH's own voice keeps its pitch
        with wave.open(io.BytesIO(data), 'rb') as audio:
            self.assertEqual((audio.getnchannels(), audio.getframerate(), audio.getsampwidth()), (1, 24000, 2))


    def test_streamed_voice_layer_matches_the_whole_line_and_joins_seamlessly(self):
        audio = (0.5 * np.sin(2 * np.pi * 220 * np.arange(24000) / 24000)).astype(np.float32)
        whole = voice.Shaper().process(audio)
        shaper = voice.Shaper()
        pieces = np.concatenate([shaper.process(audio[i:i + 1000]) for i in range(0, len(audio), 1000)])
        self.assertLess(float(np.abs(whole - pieces).max()), 1e-4)   # same sound in chunks as in one go

    def test_estimated_word_timings_follow_the_speech(self):
        audio = np.zeros(48000, np.float32)
        audio[12000:36000] = 0.3 * np.sin(np.arange(24000) / 3)
        words = voice.estimate_words("Ugh, that's rough. Which part?", audio, 24000)
        self.assertEqual([w for w, _ in words][:3], ['Ugh', ',', "that's"])
        self.assertAlmostEqual(words[0][1], .5, delta=.03)            # starts where the sound starts
        self.assertTrue(all(a <= b for (_, a), (_, b) in zip(words, words[1:])))
        self.assertLess(words[-1][1], 1.5)


class AlignmentTests(unittest.TestCase):
    def test_alignment_supports_camera_offset_yaw_pitch_and_legacy_profiles(self):
        self.assertAlmostEqual(aim_at(0.5, 0.5, [[0.2, -0.35], [0.6, 0.0], [0.8, 0.43]])[0], -0.0875)
        self.assertAlmostEqual(aim_at(0.6, 0.5, [[0.8, -0.35], [0.5, 0.0], [0.2, 0.43]])[0], -0.116667, places=5)
        self.assertEqual(aim_at(0.5, 0.3, [[0.2, -0.3, 0.4, -0.7], [0.5, -0.09, 0.3, -0.65],
                                           [0.75, 0.2, 0.35, -0.69]]), (-0.09, -0.65))

    def test_alignment_requires_settled_aim_and_saves_tracking_with_points(self):
        sight = Sight()
        camera = Device('testcam', 'Camera', ('eyes',))
        with patch.object(hub, 'selected', return_value=camera), patch.object(hub, 'get', return_value=SimpleNamespace(online=True)), patch.object(config, 'update') as save:
            sight.calibration('start', 'desk')
            with self.assertRaisesRegex(ValueError, 'still moving'):
                sight.calibration('sample', 'desk', 0)
            sight.target_source = camera.id
            for x, base, pitch in [(0.25, -0.3, -0.62), (0.50, 0, -0.7), (0.75, 0.32, -0.82)]:
                sight.calibration('aim', 'desk', base, pitch)
                sight.setup['settled'] = True
                now = time.monotonic()
                sight.sample_window.clear()
                sight.sample_window.extend((x, 0.4, now) for _ in range(4))
                sight.calibration('sample', 'desk', base, pitch)
                if base == -0.3:
                    with self.assertRaisesRegex(ValueError, 'Move sideways'):
                        sight.calibration('sample', 'desk', base, pitch)
            result = sight.calibration('save', 'desk', track=True)
            self.assertEqual(result[0], [0.25, -0.3, 0.4, -0.62])
            self.assertTrue(save.call_args.args[0]['idle'])

    def test_attention_holds_through_brief_occlusion_and_does_not_chase_largest_box(self):
        tracker = Attention()
        left = (0.2, 0.3, 0.15, 0.24)
        right = (0.65, 0.25, 0.21, 0.31)
        self.assertIsNone(tracker.update([left], 0)[1])
        self.assertEqual(tracker.update([left], 0.3)[1], 1)
        self.assertEqual(tracker.update([right], 0.5)[1], 1)
        self.assertEqual(tracker.update([left, right], 0.8)[1], 1)
        for time_stamp in np.arange(1.0, 8.31, 0.2):
            tracker.update([left, right], time_stamp)
        self.assertEqual(tracker.update([left, right], 8.5)[1], 2)

    def test_body_tracking_preserves_identity_when_looking_away_or_covering_face(self):
        from core.people import people
        from core.pointing import pose_bodies

        landmarks = [SimpleNamespace(x=0.5, y=0.5, visibility=0.0, presence=0.0) for _ in range(33)]
        landmarks[11] = SimpleNamespace(x=0.38, y=0.62, visibility=0.92, presence=0.95)
        landmarks[12] = SimpleNamespace(x=0.62, y=0.62, visibility=0.92, presence=0.95)
        bodies = pose_bodies([landmarks])
        self.assertEqual(len(bodies), 1)

        sight = Sight()
        sight.target_source = 'mac-camera'
        face_box = (0.42, 0.26, 0.16, 0.22)
        sight.attention.update([face_box], 10.0, bodies)
        visible, focus = sight.attention.update([face_box], 10.35, bodies)
        sight.attention.people[focus]['name'] = 'Brandon'
        sight.attention.people[focus]['confirmed_at'] = 10.35
        sight.attention.people[focus]['face_confirmed_at'] = 10.35

        # Face disappears for 20 seconds (looking away / face covered), while shoulders shift slightly.
        for step in range(1, 40):
            now = 10.0 + step * 0.5
            landmarks[11].x = 0.40
            landmarks[12].x = 0.64
            moved_bodies = pose_bodies([landmarks])
            visible, focus = sight.attention.update([], now, moved_bodies)
            sight.attention.people[focus]['confirmed_at'] = now
        self.assertEqual(focus, 1)
        self.assertEqual(visible[1]['name'], 'Brandon')

        sight.frame = (29.5, 1, b'jpg', {
            'size': [640, 480],
            'people': [{'id': 1, 'box': list(visible[1]['box']), 'name': 'Brandon'}],
            'focus': 1,
        })
        with (patch.object(hub, 'accepts', return_value=True),
              patch.object(people, 'names', side_effect=lambda kind: {'Brandon'} if kind == 'face' else set()),
              patch('core.sight.time.monotonic', return_value=29.6)):
            self.assertEqual(sight.solo_identity(), ('Brandon', 'body'))
            self.assertEqual(sight.solo_recognized(), 'Brandon')
            self.assertEqual(sight.in_view(), {'names': ['Brandon'], 'others': 0})

        brain = Brain()
        self.assertTrue(brain.submit('Hey BITCH, do you recognize me?', 'desk', face='Brandon', face_by='body'))
        self.assertIn('still tracking you, Brandon', brain.reply('Do you recognize me?', 'desk'))


class MotionTests(unittest.TestCase):
    def test_attention_leads_with_the_neck_and_eases_into_a_turn(self):
        desk = SimpleNamespace(cur=list(pi.REST), on=[True] * 4, BASE_SPEED=1.0,
                               S=[SimpleNamespace(us=lambda _: None) for _ in range(4)])
        motion = pi.Motion(desk)
        motion.started = True
        bases, necks = [], []
        for tick in range(100):
            motion.step('watch', 0.23, -0.62, tick * 0.02, 0.02)
            bases.append(desk.cur[0])
            necks.append(desk.cur[2])
        self.assertEqual(bases[4], 0)
        self.assertGreater(necks[4], pi.REST[2])
        velocity = np.diff([0, *bases]) / 0.02
        self.assertLessEqual(max(velocity), 0.581)
        self.assertLessEqual(max(abs(np.diff(velocity[:35]))), 0.032)
        self.assertAlmostEqual(bases[45], 0.23, delta=0.03)
        self.assertAlmostEqual(bases[-1], 0.23, delta=0.009)
        motion.step('watch', 0.42, -0.62, 2, 0.02)
        self.assertGreater(desk.cur[0], bases[-1])


    def test_reply_accent_keeps_gaze_separate_and_moves_the_body(self):
        def performance(voice_accent):
            desk = SimpleNamespace(cur=list(pi.REST), on=[True] * 4, BASE_SPEED=1.,
                                   S=[SimpleNamespace(us=lambda _: None) for _ in range(4)])
            motion = pi.Motion(desk)
            motion.rng = __import__('random').Random(1)   # same gesture variation in both runs
            motion.started = True
            for tick in range(90):
                motion.step('speak-gentle', 0., -.67, tick * .02, .02, .65, voice_accent)
            return desk.cur

        raised = performance(.12)
        dipped = performance(-.12)
        self.assertGreater(raised[2] - dipped[2], .12)
        self.assertGreater(abs(raised[3] - dipped[3]), .08)
        self.assertGreater(abs(raised[1] - dipped[1]), .02)
        self.assertLess(abs(raised[0] - dipped[0]), .002)


    def test_word_gestures_tilt_and_lean_the_head_while_talking(self):
        def talk(gesture):
            desk = SimpleNamespace(cur=list(pi.REST), on=[True] * 4, BASE_SPEED=1.,
                                   S=[SimpleNamespace(us=lambda _: None) for _ in range(4)])
            motion = pi.Motion(desk)
            motion.rng = __import__('random').Random(1)
            motion.started = True
            for tick in range(60):
                motion.step('speaking', 0., -.67, tick * .02, .02, .5, 0., None, gesture)
            return desk.cur

        still, tilted, leaning = talk((0., 0.)), talk((.3, 0.)), talk((0., .15))
        self.assertGreater(abs(tilted[3] - still[3]), .15)
        self.assertGreater(leaning[1] - still[1], .05)
        self.assertLess(abs(tilted[0] - still[0]), .01)

    def test_spoken_words_become_timed_gestures(self):
        events = voice.gestures([('No', .1), (',', .3), ('do', .5), ('you', .7), ('?', 1.), ('Yeah', 1.4), ('.', 1.7)])
        kinds = [(kind, round(at, 1)) for kind, at, _, _ in events]
        self.assertIn(('shake', .1), kinds)
        self.assertIn(('lean', .7), kinds)
        self.assertIn(('nod', 1.4), kinds)
        self.assertTrue(any(kind == 'tilt' for kind, _ in kinds))
        nod, tilt, lean = voice.gesture_at(events, 1.6)
        self.assertLess(nod, 0)


    def test_calm_watching_rests_the_base_and_writes_only_real_changes(self):
        writes = [0, 0, 0, 0]
        desk = SimpleNamespace(cur=list(pi.REST), on=[True] * 4, BASE_SPEED=1.,
                               S=[SimpleNamespace(us=lambda _, i=i: writes.__setitem__(i, writes[i] + 1)) for i in range(4)],
                               relax=lambda *joints: None)
        motion = pi.Motion(desk)
        motion.started = True
        for tick in range(500):   # ten seconds of watching someone who sits still
            motion.step('watch', .1, -.7, tick * .02, .02, calm=True)
        self.assertIn(0, motion.actor.limp)            # the base is resting unpowered
        self.assertLess(max(writes), 250)              # far fewer than 50 writes a second
        self.assertGreater(motion.wear['powered'], 9)
        busy = [0, 0, 0, 0]
        desk.S = [SimpleNamespace(us=lambda _, i=i: busy.__setitem__(i, busy[i] + 1)) for i in range(4)]
        motion = pi.Motion(desk)
        motion.started = True
        for tick in range(500):
            motion.step('watch', .1, -.7, tick * .02, .02)
        self.assertGreater(sum(busy), sum(writes))      # without calm the breathing keeps it moving

    def test_rhythm_rests_when_alone_and_sleeps_at_night(self):
        from core.rhythm import Rhythm

        rhythm = Rhythm()
        with patch.object(rhythm, 'night', return_value=False):
            self.assertEqual(rhythm.update(True, False, 0., now=1000.)[0], 'engaged')   # just arrived
            self.assertEqual(rhythm.update(True, False, 0., now=1030.)[0], 'attentive')
            self.assertEqual(rhythm.update(False, False, 0., now=1040.)[0], 'looking')
            self.assertEqual(rhythm.update(False, False, 0., now=1100.)[0], 'resting')
            self.assertEqual(rhythm.update(False, True, 1100., now=1101.)[0], 'engaged')
        with patch.object(rhythm, 'night', return_value=True):
            state, beat = rhythm.update(False, False, 1100., now=1500.)
            self.assertEqual((state, beat), ('asleep', 'doze'))
            self.assertEqual(rhythm.update(False, False, 1100., now=1510.), ('asleep', None))

    def test_sound_effects_render_for_every_action(self):
        for name, make in voice.EARCONS.items():
            sound = make()
            self.assertTrue(.1 < len(sound) / voice.SR < 1.5, name)
            self.assertLess(float(np.abs(sound).max()), .5, name)

    def test_procedural_pixar_motion_is_non_repeating_bounded_and_wear_safe(self):
        import character
        import random

        # Two procedural syntheses of the same gesture must vary organically rather than replaying identical frames.
        p1 = character.synthesize_phrase('curious', random.Random(1), side=1, mood={'valence': 0.5, 'arousal': 0.6})
        p2 = character.synthesize_phrase('curious', random.Random(2), side=1, mood={'valence': 0.5, 'arousal': 0.6})
        self.assertNotEqual(p1.keyframes, p2.keyframes)

        sfx_log = []
        relaxed = []
        desk = SimpleNamespace(
            cur=list(pi.REST), on=[True] * 4, BASE_SPEED=1.0,
            S=[SimpleNamespace(us=lambda _: None) for _ in range(4)],
            relax=lambda *joints: relaxed.append(joints),
        )
        motion = pi.Motion(desk, on_sfx=lambda name, vol: sfx_log.append((name, vol)))
        motion.started = True
        modes = [
            ('watch', 0.25, -0.65, {'valence': 0.6, 'arousal': 0.7, 'loneliness': 0.0, 'annoyance': 0.0}, False),
            ('victory', 0.0, -0.65, {'valence': 0.9, 'arousal': 0.9, 'loneliness': 0.0, 'annoyance': 0.0}, False),
            ('lonely', -0.1, -0.75, {'valence': -0.4, 'arousal': 0.2, 'loneliness': 0.85, 'annoyance': 0.0}, False),
            ('grumpy', 0.1, -0.72, {'valence': -0.2, 'arousal': 0.6, 'loneliness': 0.0, 'annoyance': 0.8}, False),
            ('watch', 0.1, -0.72, {'valence': 0.1, 'arousal': 0.3, 'loneliness': 0.0, 'annoyance': 0.0}, True),
            ('park', 0.0, -0.80, None, False),
        ]
        now = 0.0
        for mode, base, neck, mood, calm in modes:
            ticks = 450 if calm else 180
            for _ in range(ticks):
                motion.step(mode, base, neck, now, 0.02, calm=calm, mood=mood, sfx_volume=0.8)
                now += 0.02
                self.assertTrue(all(np.isfinite(desk.cur)))
                self.assertGreaterEqual(desk.cur[0], character.LIVE_LO[0] - 0.02)
                self.assertLessEqual(desk.cur[0], character.LIVE_HI[0] + 0.02)
                self.assertGreaterEqual(desk.cur[1], character.LIVE_LO[1] - 0.02)
                self.assertLessEqual(desk.cur[1], character.SLEEP_ARM_MAX + 0.02)
                self.assertGreaterEqual(desk.cur[2], character.LIVE_LO[2] - 0.02)
                self.assertLessEqual(desk.cur[2], character.LIVE_HI[2] + 0.02)
                self.assertGreaterEqual(desk.cur[3], character.LIVE_LO[3] - 0.02)
                self.assertLessEqual(desk.cur[3], character.LIVE_HI[3] + 0.02)
            if calm:
                # Calm watching detaches both the bearing base (0) and balanced head tilt (3).
                self.assertIn(0, motion.actor.limp)
                self.assertIn(3, motion.actor.limp)
        self.assertTrue(any(name == 'tada' for name, _ in sfx_log))
        self.assertTrue(any(name in ('sigh', 'whimper', 'sad') for name, _ in sfx_log))
        self.assertTrue(any(joints == () for joints in relaxed))   # full park detach

    def test_arm_settles_without_bouncing_when_holding_still(self):
        arm_writes = []
        desk = SimpleNamespace(
            cur=list(pi.REST), on=[True] * 4, BASE_SPEED=1.0, REST=pi.REST,
            S=[SimpleNamespace(us=lambda u, j=i: arm_writes.append((t_now, u)) if j == 1 else None) for i in range(4)],
            relax=lambda *joints: None,
        )
        motion = pi.Motion(desk)
        motion.started = True
        motion.next_beat = 9999.0
        t_now = 0.0
        # 1. Perform a full-body curious lean, then hold still in calm watch.
        for _ in range(110):
            motion.step('curious', 0.0, -0.8, t_now, 0.02, mood={'valence': 0.5, 'arousal': 0.6})
            t_now += 0.02
        calm_start = t_now
        arm_writes.clear()
        arm_trace = []
        for _ in range(300):   # 6 seconds of trying to stay still
            motion.step('watch', 0.0, -0.8, t_now, 0.02, calm=True, mood={'valence': 0.5, 'arousal': 0.6})
            arm_trace.append(desk.cur[1])
            t_now += 0.02
        # After settling (last 3 seconds), zero arm servo pulse writes and zero bouncing!
        late_writes = [w for ts, w in arm_writes if ts >= calm_start + 3.0]
        self.assertEqual(len(late_writes), 0)
        self.assertLess(max(arm_trace[150:]) - min(arm_trace[150:]), 0.004)
        # Even in live (non-calm) watching with mood, arm stays safely behind vertical & calm (no wild rocking).
        live_trace = []
        motion.next_beat = 9999.0
        for _ in range(300):
            motion.step('watch', 0.0, -0.8, t_now, 0.02, calm=False, mood={'valence': 0.6, 'arousal': 0.5})
            live_trace.append(desk.cur[1])
            t_now += 0.02
        self.assertLess(max(live_trace[100:]), -0.45)   # safely behind top-dead-center (gear preload preserved)
        self.assertLess(max(live_trace[100:]) - min(live_trace[100:]), 0.06)

    def test_unknown_arrival_waits_patiently_for_face_checks(self):
        from core import life as life_mod
        from core.people import people as enrolled_people
        from core.rhythm import rhythm

        rhythm.wake_now()
        mgr = life_mod.Life()
        mgr.owner_name = 'Brandon'
        fake_brain = SimpleNamespace(busy=threading.Event(), followup_seconds=lambda: 0.0, announce=Mock())
        fake_hearing = SimpleNamespace(ready=True, capture=None, activity_at=0.0)
        state = {'age': 4.0, 'face_checks': 2, 'face_visible': True}
        fake_sight = SimpleNamespace(
            direct=Mock(return_value='accepted'),
            met={},
            people_snapshot=lambda: {
                'camera': 'cam', 'received': time.monotonic(), 'image': b'jpg',
                'people': [{'id': 99, 'name': None, 'face_fresh': False, 'age': state['age'],
                            'face_checks': state['face_checks'], 'face_visible': state['face_visible'],
                            'center': (0.5, 0.4), 'box': (0.4, 0.3, 0.2, 0.2)}],
            },
        )
        with (patch.object(hub, 'sight', fake_sight), patch.object(hub, 'brain', fake_brain),
              patch.object(hub, 'hearing', fake_hearing), patch.object(hub, 'selected', return_value=SimpleNamespace(id='desk')),
              patch.object(enrolled_people, 'names', return_value={'Brandon'}),
              patch.object(config, 'get', side_effect=lambda k, d=None: {'check_ins': True, 'muted': False, 'volume': 80}.get(k, d))):
            # Too early (4s, only 2 face checks) -> MUST NOT ask "who are you?" yet!
            mgr._tick_arrivals(time.monotonic() + 50.0)
            fake_brain.announce.assert_not_called()
            # Enough time (11s) but looking away (face_visible=False) -> STILL waits!
            state.update(age=11.0, face_checks=7, face_visible=False)
            mgr._tick_arrivals(time.monotonic() + 60.0)
            fake_brain.announce.assert_not_called()
            # Clear frontal checks (>=6) and >=9s -> now politely asks who they are.
            state.update(age=11.0, face_checks=7, face_visible=True)
            mgr._tick_arrivals(time.monotonic() + 70.0)
            fake_brain.announce.assert_called_once()
            self.assertIn('what’s your name', fake_brain.announce.call_args.args[1].lower())

    def test_memory_consolidation_relationships_and_visual_callbacks(self):
        owner = 'ShirtDebateFixture'
        transcript = ('Them: White shirts are more professional than blue shirts, fight me.\n'
                      'BITCH: Blue looks sharper on camera.\n'
                      'Them: My mom Sarah agrees with me. Anyway I am taking a nap for two hours.')
        payload = json.dumps({
            'summary': 'ShirtDebateFixture argued white shirts are more professional than blue shirts and took a nap.',
            'facts': [],
            'debates': [{'quote': 'White shirts are more professional than blue shirts',
                         'text': 'Argued white shirts are more professional than blue shirts',
                         'triggers': 'white shirt, blue shirt, shirt'}],
            'people': [{'quote': 'My mom Sarah agrees with me', 'name': 'Sarah', 'relation': "ShirtDebateFixture's mom"}],
            'status': {'quote': 'I am taking a nap for two hours', 'text': 'Taking a nap', 'hours': 2},
            'schedules': [],
        })
        try:
            memory.consolidate_conversation(owner, transcript, chat_fn=lambda *a, **k: payload)
            hit = memory.visual_callbacks(owner, 'putting on a blue button-up shirt')
            self.assertIsNotNone(hit)
            self.assertIn('white shirts', hit['text'].lower())
            # Household context surfaces active statuses & known people even before an unknown visitor is enrolled.
            household = memory.household_context()
            self.assertIn('taking a nap', household.lower())
            self.assertIn('Sarah', household)
            self.assertIsNone(memory.context(None, 'anything'))
            # Relationship introduction extracts both name and relation.
            brain = Brain()
            with patch.object(hub, 'sight', None), patch('core.people.people.learn'):
                answer, note = brain.meet("Hi, I'm Brandon's mom, Sarah.", 'desk')
            self.assertIsNone(answer)
            self.assertIn('Sarah', note)
            self.assertEqual(memory.person_info('Sarah')['relation'], 'Brandon’s mom')
        finally:
            memory.forget(owner, 'everything')
            for row in memory.everything():
                if row['about'] == owner:
                    memory.delete(row['id'])

    def test_small_talk_and_commands_leave_no_diary_entry(self):
        owner = 'SmallTalkFixture'
        transcript = ('Them: Hey what is the weather today in La Crescenta\n'
                      'BITCH: Sunny, 72.\n'
                      'Them: Cool, set a timer for ten minutes and do a little dance for me')
        payload = json.dumps({
            'summary': 'SmallTalkFixture asked about the weather and set a ten minute timer.',
            'memorable': False, 'facts': [], 'debates': [], 'people': [],
            'status': {'quote': '', 'text': '', 'hours': 0}, 'schedules': []})
        memory.consolidate_conversation(owner, transcript, chat_fn=lambda *a, **k: payload)
        self.assertEqual(memory.episodes(owner), [])

    def test_memory_only_keeps_what_the_person_actually_said(self):
        owner = 'GroundingFixture'
        transcript = ('Them: I just ordered a lazy Susan bearing, it comes Friday.\n'
                      'BITCH: You also have a dog named Max and love Valorant.\n'
                      'Them: Ha. If I won the lottery I would buy a Ferrari. Wake me at 7 tomorrow.')
        payload = json.dumps({
            'summary': 'GroundingFixture ordered a lazy Susan bearing and plays Valorant with his dog Max.',
            'facts': [{'quote': 'I just ordered a lazy Susan bearing', 'fact': 'Ordered a lazy Susan bearing'},
                      {'quote': 'I have a dog named Max', 'fact': 'Has a dog named Max'},                # never said
                      {'quote': 'You also have a dog named Max', 'fact': 'Has a dog named Max'},        # BITCH said it
                      {'quote': 'If I won the lottery I would buy a Ferrari', 'fact': 'Wants a Ferrari'}],  # hypothetical
            'debates': [], 'people': [],
            'status': {'quote': '', 'text': '', 'hours': 0},
            'schedules': [{'quote': 'Wake me at 7 tomorrow', 'title': 'Wake up', 'hour': 7, 'minute': 0,
                           'days': 'tomorrow', 'kind': 'wakeup'}],                                    # one-off
        })
        try:
            memory.consolidate_conversation(owner, transcript, chat_fn=lambda *a, **k: payload)
            self.assertEqual(memory.recall(owner), ['Ordered a lazy Susan bearing'])
            self.assertEqual(memory.episodes(owner), [])          # the summary repeated BITCH's claims
            self.assertEqual(memory.list_schedules(owner), [])
            # Rewording something already known replaces it instead of adding a second copy.
            memory.remember(owner, 'Ordered a lazy Susan bearing for the base')
            self.assertEqual(len(memory.recall(owner)), 1)
        finally:
            memory.forget(owner, 'everything')

    def test_memory_cleanup_drops_junk_duplicates_and_what_the_review_flags(self):
        owner = 'CleanFixture'
        try:
            with memory.lock, memory.database:
                for text in ('Likes oat milk in coffee', 'Likes oat milk in his coffee',
                             'CleanFixture and the user met for the first time', 'Favorite color is blue',
                             'Favorite color is red', 'Is building a desk robot'):
                    memory.database.execute("insert into memories(t, kind, about, text, importance) values (?, 'fact', ?, ?, 3)",
                                            (time.time(), owner, text))
            ids = {text: row_id for row_id, _, _, text, _ in
                   [(r['id'], r['kind'], r['about'], r['text'], r['t']) for r in memory.everything() if r['about'] == owner]}
            review = json.dumps({'drop': [{'id': ids['Favorite color is blue'], 'why': 'contradicted'},
                                          {'id': 999999, 'why': 'nonsense'}]})   # unknown ids are ignored
            removed = memory.clean(owner, chat_fn=lambda *a, **k: review)
            reasons = {item['text']: item['why'] for item in removed}
            self.assertEqual(reasons['CleanFixture and the user met for the first time'], 'junk')
            self.assertEqual(reasons['Likes oat milk in coffee'], 'duplicate')
            self.assertEqual(reasons['Favorite color is blue'], 'contradicted')
            self.assertEqual(sorted(memory.recall(owner)),
                             ['Favorite color is red', 'Is building a desk robot', 'Likes oat milk in his coffee'])
        finally:
            memory.forget(owner, 'everything')

    def test_nap_companion_alarm_and_notifications(self):
        from core import life as life_mod, notifications
        from core.rhythm import rhythm

        self.assertTrue(notifications.push('Messages', 'Mom', 'Dinner at 7!'))
        self.assertIn('Dinner at 7!', notifications.summary(limit=5))
        target = life_mod.parse_wake_time('wake me up in 45 minutes')
        self.assertIsNotNone(target)
        self.assertAlmostEqual(target - time.time(), 45 * 60, delta=5)

        mgr = life_mod.Life()
        with patch.object(life_mod.threading, 'Timer'):
            reply = mgr.handle_utterance("I'm going to take a nap for 2 hours", 'desk', 'NapFixture')
        self.assertIn('nap with you', reply)
        self.assertTrue(mgr.napping)
        self.assertTrue(any('nap' in text.lower() for _, text, *_ in memory.active_statuses('NapFixture')))

        mgr.nap_started_at = time.time() - 10
        notifications.push('Calendar', 'Design Review', 'Starts in 15 min')
        wake_msg = mgr.wake_from_nap('desk', 'NapFixture', trigger_briefing=False)
        self.assertFalse(mgr.napping)
        self.assertEqual(mgr.active_pose(), 'victory')
        self.assertIn('Design Review', wake_msg)
        self.assertFalse(memory.active_statuses('NapFixture'))
        rhythm.wake_now()

    def test_auto_sleep_detection_and_safe_wake_guard(self):
        from core import life as life_mod
        from core.rhythm import rhythm

        rhythm.wake_now()
        mgr = life_mod.Life()
        mgr.last_checkin_at = time.monotonic()   # even right after a check-in, auto-sleep must still work!
        fake_sight = SimpleNamespace(
            solo_recognized=lambda: 'AutoSleepFixture',
            current_scene=lambda: (b'frame', 1),
            people_snapshot=lambda: {
                'camera': 'cam', 'received': time.monotonic(), 'image': b'frame',
                'people': [{'id': 1, 'name': 'AutoSleepFixture', 'face_fresh': True, 'age': 10.0,
                            'center': (0.5, 0.5), 'box': (0.4, 0.3, 0.2, 0.2)}],
            },
        )
        fake_hearing = SimpleNamespace(ready=True, capture=None, activity_at=time.monotonic() - 120)
        fake_brain = SimpleNamespace(busy=threading.Event(), followup_seconds=lambda: 0.0, announce=Mock())
        with (patch.object(hub, 'sight', fake_sight), patch.object(hub, 'hearing', fake_hearing),
              patch.object(hub, 'brain', fake_brain), patch.object(config, 'get', side_effect=lambda k, d=None: True if k == 'muted' else d),
              patch.object(life_mod.gaze, 'observe_scene', return_value={'emotion': 'sleeping', 'activity': 'head down', 'notable': ''})):
            t0 = time.monotonic() + 100.0
            mgr._tick_observations(t0)
            self.assertFalse(mgr.napping)   # 1st sighting alone does not sleep
            mgr._tick_observations(t0 + 50.0)
            self.assertTrue(mgr.napping)
            self.assertTrue(mgr.auto_napping)
            self.assertEqual(rhythm.state, 'asleep')
            # Still sleeping 5 minutes later with face in view -> MUST NOT falsely wake up!
            mgr.nap_started_at = time.time() - 300
            mgr._tick_arrivals(t0 + 350.0)
            self.assertTrue(mgr.napping)
            fake_brain.announce.assert_not_called()
        # Once visibly awake, _tick_arrivals wakes Brandon and celebrates!
        with (patch.object(hub, 'sight', fake_sight), patch.object(hub, 'hearing', fake_hearing),
              patch.object(hub, 'brain', fake_brain),
              patch.object(life_mod.gaze, 'observe_scene', return_value={'emotion': 'neutral', 'activity': 'sitting up', 'notable': ''})):
            mgr._tick_arrivals(t0 + 420.0)
            self.assertFalse(mgr.napping)
            self.assertEqual(mgr.active_pose(), 'victory')
            fake_brain.announce.assert_called_once()
        memory.clear_status('AutoSleepFixture')
        rhythm.wake_now()

    def test_daily_school_schedule_reminders_and_alarm_dismissal(self):
        from datetime import datetime
        from core import life as life_mod
        from core.rhythm import rhythm

        owner = 'ScheduleFixture'
        mgr = life_mod.Life()
        try:
            r1 = mgr.handle_utterance('Wake me up at 8:00 AM to get ready for school', 'desk', owner)
            self.assertIn('8:00 AM', r1)
            self.assertIn('weekdays', r1)
            self.assertIn('to get ready for school', r1)

            r2 = mgr.handle_utterance('Wake me up tomorrow at 8:00 AM for school', 'desk', owner)
            self.assertIn('Alarm set for 8:00 AM for school', r2)
            self.assertEqual(len(memory.list_schedules(owner)), 1)   # tomorrow is one-off, not added to recurring table

            r3 = mgr.handle_utterance('Set an alarm for 7 AM', 'desk', owner)
            self.assertIn('7:00 AM', r3)
            self.assertNotIn('to 7 AM', r3)

            r4 = mgr.handle_utterance('Remind me at 4:30 PM about my dentist appointment', 'desk', owner)
            self.assertIn('about my dentist appointment', r4)
            self.assertIn('4:30 PM', r4)

            r5 = mgr.handle_utterance('Remind me every weekday at 7:45 AM to grab my charger', 'desk', owner)
            self.assertIn('to grab my charger', r5)
            self.assertIn('mon,tue,wed,thu,fri', r5)

            listed_alarms = mgr.handle_utterance('What are my alarms?', 'desk', owner)
            self.assertIn('get ready for school', listed_alarms)
            self.assertNotIn('grab my charger', listed_alarms)
            listed_rems = mgr.handle_utterance('What are my reminders?', 'desk', owner)
            self.assertIn('grab my charger', listed_rems)
            self.assertIn('dentist appointment', listed_rems)
            self.assertIn('Known schedule', memory.context(owner, 'alarm'))

            # Saturday 8:00 AM -> weekday school alarm must NOT fire!
            fake_brain = SimpleNamespace(busy=threading.Event(), announce=Mock())
            mgr.alarm_ringing = False
            with patch.object(hub, 'brain', fake_brain):
                sat_8am = datetime(2026, 11, 28, 8, 0, 0).astimezone()   # Saturday
                mgr._tick_schedule(time.monotonic(), now_dt=sat_8am)
                self.assertFalse(mgr.alarm_ringing)
                # Monday 8:00 AM -> weekday school alarm FIRES!
                mon_8am = datetime(2026, 11, 30, 8, 0, 0).astimezone()   # Monday
                mgr._tick_schedule(time.monotonic(), now_dt=mon_8am)
                self.assertTrue(mgr.alarm_ringing)
                self.assertEqual(mgr.active_pose(), 'alarm')
                # Alarm ringing allows hands-free dismissal & snooze without wake word!
                with patch.object(life_mod, 'life', mgr), patch('core.brain.life', mgr):
                    b = Brain()
                    self.assertTrue(b.addressed("I'm up", 'desk', time.monotonic()))
                    self.assertTrue(b.addressed("Snooze 10 minutes", 'desk', time.monotonic()))
                    self.assertFalse(b.addressed("Random background chatter", 'desk', time.monotonic()))
                # Dismissing turns off alarm and celebrates.
                done = mgr.handle_utterance("I'm up", 'desk', owner)
                self.assertFalse(mgr.alarm_ringing)
                self.assertIn('Alarm off', done)
                # Monday 8:01 AM -> does NOT double-fire within 12h.
                mgr._tick_schedule(time.monotonic(), now_dt=datetime(2026, 11, 30, 8, 1, 0).astimezone())
                self.assertFalse(mgr.alarm_ringing)
                # Reminder while napping queues into pending_highlights for wake-up!
                mgr.napping = True
                mgr.nap_owner = owner
                mgr._tick_schedule(time.monotonic(), now_dt=datetime(2026, 11, 30, 7, 45, 0).astimezone())
                self.assertTrue(any('grab my charger' in h for h in mgr.pending_highlights))
                wake_msg = mgr.wake_from_nap('desk', owner, trigger_briefing=False)
                self.assertIn('grab my charger', wake_msg)

            canceled = mgr.handle_utterance('Cancel my 8:00 alarm', 'desk', owner)
            self.assertIn('Done', canceled)
        finally:
            memory.remove_schedule(owner, 'all')
            memory.clear_status(owner)
            rhythm.wake_now()

    def test_memory_aware_excited_notification_reactions(self):
        from core import life as life_mod, notifications
        from core.rhythm import rhythm

        owner = 'PackageFixture'
        rhythm.wake_now()
        with notifications.lock:
            notifications.pushed.clear()
        mgr = life_mod.Life()
        mgr.owner_name = owner
        mgr.started_at = mgr.notif_cursor = time.time() - 0.1
        fake_brain = SimpleNamespace(busy=threading.Event(), followup_seconds=lambda: 0.0, announce=Mock())
        try:
            memory.remember(owner, 'Ordered a lazy Susan bearing for the robot base', importance=4)
            # Promo spam must NOT match or interrupt!
            self.assertIsNone(memory.notification_match(owner, 'Amazon: 20% off Prime Day deals today!'))
            notifications.push('Amazon', 'Prime Day Deals', 'Save 20% on kitchen gadgets today!')
            with (patch.object(hub, 'brain', fake_brain), patch.object(mgr, 'primary_owner', return_value=owner)):
                mgr._tick_notifications(time.monotonic() + 20.0, force=True)
            fake_brain.announce.assert_not_called()

            # Real Amazon delivery notification matches the remembered order and triggers excited victory reaction!
            hit = memory.notification_match(owner, 'Amazon: Your package has been delivered!')
            self.assertIsNotNone(hit)
            self.assertIn('lazy susan', hit['text'].lower())
            notifications.push('Amazon', 'Delivered', 'Your package was delivered to your front door!')
            with (patch.object(hub, 'brain', fake_brain), patch.object(mgr, 'primary_owner', return_value=owner),
                  patch.object(life_mod.llm, 'chat', return_value='Ooh PackageFixture, your lazy Susan bearing just arrived!')):
                mgr._tick_notifications(time.monotonic() + 40.0, force=True)
            fake_brain.announce.assert_called_once()
            self.assertIn('lazy Susan', fake_brain.announce.call_args.args[1])
            self.assertEqual(mgr.active_pose(), 'victory')
            # Second poll deduplicates the same notification.
            with (patch.object(hub, 'brain', fake_brain), patch.object(mgr, 'primary_owner', return_value=owner)):
                mgr._tick_notifications(time.monotonic() + 60.0, force=True)
            self.assertEqual(fake_brain.announce.call_count, 1)

            # Delivery while sleeping queues for wake-up briefing!
            mgr.napping = True
            mgr.nap_owner = owner
            notifications.push('UPS', 'Package Arrived', 'Delivered at front porch')
            with (patch.object(hub, 'brain', fake_brain), patch.object(mgr, 'primary_owner', return_value=owner)):
                mgr._tick_notifications(time.monotonic() + 80.0, force=True)
            self.assertEqual(len(mgr.pending_highlights), 1)
            wake_msg = mgr.wake_from_nap('desk', owner, trigger_briefing=False)
            self.assertIn('UPS', wake_msg)
        finally:
            memory.forget(owner, 'everything')
            rhythm.wake_now()

    def test_multimodal_arrivals_mom_during_nap_and_group_greetings(self):
        from core import life as life_mod
        from core.rhythm import rhythm

        rhythm.wake_now()
        mgr = life_mod.Life()
        mgr.owner_name = 'Brandon'
        mgr.napping = True
        mgr.nap_owner = 'Brandon'
        mgr.nap_started_at = time.time() - 30
        memory.set_status('Brandon', 'Brandon is taking a nap right now and should be up around 4:00 PM', ttl_seconds=3600, tag='nap')
        fake_brain = SimpleNamespace(busy=threading.Event(), followup_seconds=lambda: 0.0, announce=Mock())
        fake_hearing = SimpleNamespace(ready=True, capture=None, activity_at=0.0)
        fake_sight = SimpleNamespace(
            direct=Mock(return_value='accepted'),
            people_snapshot=lambda: {
                'camera': 'cam', 'received': time.monotonic(), 'image': b'jpg',
                'people': [{'id': 77, 'name': None, 'face_fresh': True, 'age': 3.5,
                            'center': (0.6, 0.4), 'box': (0.5, 0.3, 0.2, 0.2)}],
            },
        )
        try:
            with (patch.object(hub, 'sight', fake_sight), patch.object(hub, 'brain', fake_brain),
                  patch.object(hub, 'hearing', fake_hearing), patch.object(hub, 'selected', return_value=SimpleNamespace(id='desk')),
                  patch.object(config, 'get', side_effect=lambda k, d=None: {'check_ins': True, 'muted': False, 'volume': 80}.get(k, d))):
                mgr._tick_arrivals(time.monotonic() + 50.0)
            fake_brain.announce.assert_called_once()
            announced = fake_brain.announce.call_args.args[1]
            self.assertIn('taking a nap', announced)
            self.assertIn('who are you', announced.lower())
            self.assertIsNotNone(mgr.awaiting_intro)

            # Mom answers "I'm his mom, Sarah" -> enrolls Sarah with relation "Brandon’s mom"!
            b = Brain()
            with patch.object(hub, 'sight', None), patch('core.people.people.learn'), patch('core.brain.life', mgr):
                answer, note = b.meet("I'm his mom, Sarah", 'desk')
            self.assertIsNone(answer)
            self.assertIn('Sarah', note)
            self.assertEqual(memory.person_info('Sarah')['relation'], 'Brandon’s mom')

            # Awake group arrival (1 known + 2 unknown) -> greets known, describes unknown, asks relation.
            mgr.napping = False
            mgr.last_checkin_at = 0.0
            fake_brain.announce.reset_mock()
            group_sight = SimpleNamespace(
                direct=Mock(return_value='accepted'),
                people_snapshot=lambda: {
                    'camera': 'cam', 'received': time.monotonic(), 'image': b'jpg',
                    'people': [
                        {'id': 1, 'name': 'Brandon', 'face_fresh': True, 'age': 4.0, 'center': (0.2, 0.4), 'box': (0.1, 0.3, 0.15, 0.2)},
                        {'id': 2, 'name': None, 'face_fresh': True, 'age': 4.0, 'center': (0.5, 0.4), 'box': (0.4, 0.3, 0.22, 0.2)},
                        {'id': 3, 'name': None, 'face_fresh': True, 'age': 4.0, 'center': (0.8, 0.4), 'box': (0.7, 0.3, 0.16, 0.2)},
                    ],
                },
            )
            with (patch.object(hub, 'sight', group_sight), patch.object(hub, 'brain', fake_brain),
                  patch.object(hub, 'hearing', fake_hearing), patch.object(hub, 'selected', return_value=SimpleNamespace(id='desk')),
                  patch.object(life_mod.gaze, 'describe_person', return_value='in the red hoodie'),
                  patch.object(config, 'get', side_effect=lambda k, d=None: {'check_ins': True, 'muted': False, 'volume': 80}.get(k, d))):
                mgr._tick_arrivals(time.monotonic() + 200.0)
            fake_brain.announce.assert_called_once()
            line = fake_brain.announce.call_args.args[1]
            self.assertIn('Hey Brandon!', line)
            self.assertIn('in the red hoodie', line)
            self.assertIn('how do you know Brandon', line)
        finally:
            memory.clear_status('Brandon')
            rhythm.wake_now()


class CharacterTests(unittest.TestCase):
    def test_idle_gesture_moves_distinct_joints_and_returns_to_the_gaze(self):
        desk = SimpleNamespace(cur=list(pi.REST), on=[True] * 4, BASE_SPEED=1.0,
                               S=[SimpleNamespace(us=lambda _: None) for _ in range(4)])
        motion = pi.Motion(desk)
        motion.started = True
        motion.mode = 'watch'
        motion.next_beat = 99.0
        motion.idle_beat = (pi.BEATS['curious'], 0.0, 1)
        poses = []
        for index in range(165):
            motion.step('watch', 0.0, -0.8, index * 0.02, 0.02)
            poses.append(desk.cur[:])
        self.assertLess(min(pose[1] for pose in poses), -0.807)
        self.assertGreater(max(pose[1] for pose in poses), -0.783)
        self.assertGreater(max(pose[3] for pose in poses), 0.06)
        self.assertAlmostEqual(poses[-1][3], 0, delta=.008)

    def test_an_idle_glance_does_not_cancel_itself(self):
        desk = SimpleNamespace(cur=list(pi.REST), on=[True] * 4, BASE_SPEED=1.0,
                               S=[SimpleNamespace(us=lambda _: None) for _ in range(4)])
        motion = pi.Motion(desk)
        motion.started = True
        motion.mode = 'watch'
        motion.next_beat = 99.0
        motion.idle_beat = (pi.BEATS['glance'], 0.0, 1)
        motion.idle_anchor = (0.0, -0.8)
        for index in range(61):
            motion.step('watch', 0.0, -0.8, index * 0.02, 0.02)
        self.assertGreater(desk.cur[0], 0.1)
        self.assertIsNotNone(motion.idle_beat)
        motion.step('watch', 0.30, -0.8, 1.23, 0.02)
        self.assertIsNone(motion.idle_beat)

    def test_profiles_match_confidently_and_allow_forgetting(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(config, 'HOME', Path(directory)):
            profiles = People()
            profiles.save({'First': {'voice': [[1.0, 0.0]]}, 'Second': {'voice': [[0.0, 1.0]]}})
            self.assertEqual(profiles.match('voice', [.99, .01]), 'First')
            self.assertIsNone(profiles.match('voice', [.71, .70]))
            self.assertEqual(profiles.path.stat().st_mode & 0o777, 0o600)
            profiles.remove('First')
            self.assertIsNone(profiles.match('voice', [.99, .01]))


class JointAttentionTests(unittest.TestCase):
    def test_finger_follow_is_distinct_from_a_point_request(self):
        from core.pointing import index_tip
        self.assertEqual(gaze.request('Could you follow my finger around?'), ('follow', None))
        self.assertEqual(gaze.request('Stop following my finger.'), ('stop-follow', None))
        hand = [SimpleNamespace(x=.5, y=.6, z=0.) for _ in range(21)]
        for index, y in ((5, .54), (6, .48), (7, .41), (8, .33)):
            hand[index].y = y
        self.assertEqual(index_tip([hand]), (.5, .33))
        self.assertIsNone(index_tip([hand, hand]))

    def test_geometric_point_projects_beyond_the_hand(self):
        from core.pointing import pointing_region
        landmarks = [SimpleNamespace(x=0, y=0, visibility=0, presence=0) for _ in range(33)]
        for index, x, y in ((11, .27, .47), (13, .36, .44), (15, .46, .42), (19, .50, .41)):
            landmarks[index] = SimpleNamespace(x=x, y=y, visibility=.95, presence=.96)
        target = pointing_region(landmarks, 4/3)
        self.assertGreater(target[0], .61)
        self.assertLess(target[1], .42)
        landmarks[15].visibility = .2
        self.assertIsNone(pointing_region(landmarks, 4/3))

    def test_gestures_must_be_stable_near_the_addressed_speech(self):
        from core.pointing import Pointing
        pointer = Pointing()
        for timestamp in (10.0, 10.13, 10.26, 10.39):
            pointer.observe('wide', timestamp, (.71, .40, 1., 0.))
        self.assertEqual(pointer.during('wide', (9.8, 10.5), 12.3), (.71, .40))
        self.assertIsNone(pointer.during('other', (9.8, 10.5), 12.3))
        self.assertIsNone(pointer.during('wide', (13., 13.8), 14.))
        for timestamp in (10.60, 10.73, 10.86, 10.99):
            pointer.observe('wide', timestamp, (.25, .40, -1., 0.))
        self.assertIsNone(pointer.during('wide', (9.8, 11.0), 12.4))

    def test_addressed_gaze_reports_uncertainty_and_keeps_camera_provenance(self):
        brain = Brain()
        fake = SimpleNamespace(
            direction_scene=lambda: ('phone', 50., b'jpg', None, 1),
            pointing=SimpleNamespace(ready=True, during=lambda *args: (.7, .4)),
        )
        fake.direct = Mock(return_value='accepted')
        with patch.object(hub, 'sight', fake):
            self.assertTrue(brain.submit('Hey BITCH, look there.', 'mic', 48., speech_end=49.))
            self.assertEqual(brain.reply('Look there.', 'mic'), 'Right there?')
            fake.direct.assert_called_once_with('phone', 50., (.7, .4), 'point')
            with patch.object(gaze, 'locate', return_value=('several', None)):
                self.assertIn('Which one?', brain.reply('Look at the mug.', 'mic'))
            fake.direct.assert_called_once()
        self.assertEqual(gaze.request('Could you look towards the blue mug?'), ('object', 'the blue mug'))
        self.assertIsNone(gaze.request('What’s that?'))

    def test_object_coordinates_must_be_plausible(self):
        with patch.object(gaze.llm, 'chat', return_value='{"status":"one","box":[650,300,810,560]}'):
            self.assertEqual(gaze.locate(b'jpg', 'blue cup'), ('one', (.73, .43)))
        with patch.object(gaze.llm, 'chat', return_value='{"status":"one","box":[0,0,1000,1000]}'):
            self.assertEqual(gaze.locate(b'jpg', 'blue cup'), ('missing', None))


class InteractionTests(unittest.TestCase):
    def test_head_mirror_needs_sustained_tilt_and_rearms_on_neutral(self):
        gesture = HeadGesture()
        tilted = [0, 0, 0, 0, 8, 10, 30, 18]
        neutral = [0, 0, 0, 0, 8, 10, 30, 10]
        for now in (1, 1.1, 1.3):
            gesture.observe(3, tilted, now, True)
        self.assertIsNone(gesture.mode)
        gesture.observe(3, tilted, 1.5, True)
        self.assertEqual(gesture.mode, 'mirror-left')
        until = gesture.until
        gesture.observe(3, tilted, 15, True)
        self.assertEqual(until, gesture.until)
        gesture.observe(3, neutral, 15.2, True)
        gesture.observe(3, tilted, 16, False)
        gesture.observe(3, tilted, 16.5, False)
        self.assertEqual(gesture.mode, 'mirror-right')
        gesture.observe(4, None, 17)
        self.assertIsNone(gesture.mode)

    def test_mic_gate_and_turn_phase_through_mid_sentence_expiry(self):
        brain, hearing = Brain(), Hearing()
        hearing.whisper_ready = hearing.detector_ready = True
        now = time.monotonic()
        with patch.object(hub, 'brain', brain), patch.object(hub, 'accepts', return_value=True):
            brain.busy.set()
            hearing.feed('desk', np.zeros(512))
            # Kept as lead-in for the next turn rather than dropped.
            self.assertFalse(hearing.audio.empty())
            brain.busy.clear()
            brain.followup = ('desk', now-.1)
            hearing.capture = ('desk', brain.revision, now-1., now)
            self.assertEqual(hearing.phase(), 'Listening')
            hearing.capture = ('desk', brain.revision, now, now)
            self.assertEqual(hearing.phase(), 'Checking for name')
            brain.revision += 1
            self.assertIsNone(hearing.phase())

    def test_visual_questions_refresh_image_without_storing_frames(self):
        brain = Brain()
        with patch.object(hub, 'sight') as sight, patch('core.brain.llm.chat', return_value='A mug.') as chat:
            sight.current_scene.side_effect = [(b'one', 1), (b'two', 1), (None, None)]
            brain.reply('What am I holding?', 'desk')
            first = chat.call_args.args[0][-1]['images']
            brain.reply('And now?', 'desk')
            self.assertNotEqual(first, chat.call_args.args[0][-1]['images'])
            self.assertIn('camera', brain.reply('What do you see?', 'desk'))
            self.assertEqual(chat.call_count, 2)
            self.assertFalse(any('images' in item for turns in brain.history.values() for item in turns))


class ConnectionTests(unittest.TestCase):
    def test_pairs_over_https_and_rejects_unnamed_clients(self):
        from fastapi.testclient import TestClient
        from core.server import app

        with patch.object(hub, 'brain', Brain()), patch.object(hub, 'hearing', SimpleNamespace(ready=False)):
            with TestClient(app, base_url='http://127.0.0.1', client=('127.0.0.1', 50000)) as local:
                code = local.get('/api/pair-code').json()['code']
                self.assertEqual(local.post('/api/settings', json={'idle': False},
                                            headers={'Origin': 'https://elsewhere.invalid'}).status_code, 403)
            with TestClient(app, base_url='https://host.local:8781', client=('192.168.1.22', 50000)) as phone:
                self.assertEqual(phone.get('/api/state').status_code, 401)
                self.assertEqual(phone.post('/api/pair', json={'code': code}).status_code, 200)
                state = phone.get('/api/state')
                self.assertEqual(state.status_code, 200)
                self.assertNotIn('robot_key', state.json()['settings'])
                with phone.websocket_connect('wss://host.local:8781/link/' + 'a' * 32) as link:
                    link.send_text('ears,eyes')
                    self.assertTrue(link.receive_json()['device'].startswith('web-'))
                self.assertEqual(phone.post('/api/settings', json={'robot_key': 'someone'}).status_code, 400)

    def test_server_wake_notify_and_state_endpoints(self):
        from fastapi.testclient import TestClient
        from core.server import app
        from core import life as life_mod, notifications
        from core.rhythm import rhythm

        brain = Brain()
        memory.upsert_person('MomApiFixture', relation='Brandon’s mom')
        with patch.object(hub, 'brain', brain), patch.object(hub, 'hearing', SimpleNamespace(ready=False, activity_at=0.0)):
            with TestClient(app, base_url='http://127.0.0.1', client=('127.0.0.1', 50000)) as local:
                self.assertEqual(local.post('/api/notify', json={'app': 'Amazon', 'title': 'Delivered', 'body': 'At door'}).status_code, 200)
                self.assertEqual(local.post('/api/notify', json={'app': 'Empty'}).status_code, 400)
                self.assertIn('At door', notifications.summary(limit=5))
                rhythm.sleep_now()
                self.assertEqual(rhythm.state, 'asleep')
                self.assertEqual(local.post('/api/wake').status_code, 200)
                self.assertEqual(rhythm.state, 'engaged')
                st = local.get('/api/state').json()
                self.assertIn('life', st)
                self.assertIn('rhythm', st)
                self.assertFalse(st['life']['sleeping'])


class PiProtocolTests(unittest.TestCase):
    def test_chatgpt_handoff_prompt_carries_the_request(self):
        self.assertIn('passing along their request on their behalf', macros.format_prompt('Find me a desk fan.'))
        self.assertIn('\nFind me a desk fan.\n', macros.format_prompt('Find me a desk fan.'))

    def test_chatgpt_effort_is_instant_for_quick_lookups_and_medium_for_reasoning(self):
        from core import helper

        for quick in ("What's the weather today?", 'What time does Costco close?', 'Who won the game last night?',
                      'Do I have anything on my calendar tomorrow?'):
            self.assertEqual(helper.effort(quick), 'fast', quick)
        for deep in ('Give me my morning briefing.', 'Compare the M4 Pro and M1 Pro for coding.',
                     'Plan a weekend in Monterey.', 'Explain how a brushless motor works.', 'Should I buy a 3D printer?'):
            self.assertEqual(helper.effort(deep), 'think', deep)
        with tempfile.TemporaryDirectory() as folder, patch.object(macros, 'QUEUE', Path(folder)):
            macros.enqueue({'name': 'agent', 'id': '4' * 32, 'prompt': 'Weather?', 'auto_send': True, 'mode': 'fast'})
            self.assertEqual(macros.read_job('4' * 32)['mode'], 'fast')

    def test_devtools_websocket_frames_round_trip(self):
        import desktop_chatgpt as dc

        left, right = socket.socketpair()
        client = dc.Socket.__new__(dc.Socket)
        client.sock, client.buffer = left, b''
        try:
            big = 'x' * 70000
            for text in ('hello', 'y' * 300, big):
                sender = threading.Thread(target=client.send, args=(text,))
                sender.start()
                raw = b''
                while True:
                    raw += right.recv(200000)
                    size = raw[1] & 0x7F
                    head = 2 + (2 if size == 126 else 8 if size == 127 else 0) + 4
                    length = (size if size < 126 else int.from_bytes(raw[2:4 if size == 126 else 10], 'big'))
                    if len(raw) >= head + length:
                        break
                sender.join(5)
                mask, body = raw[head - 4:head], raw[head:head + length]
                self.assertEqual(bytes(b ^ mask[i % 4] for i, b in enumerate(body)).decode(), text)
            # The server sends unmasked frames, possibly split into fragments.
            right.sendall(bytes([0x01, 3]) + b'abc' + bytes([0x80, 126]) + (300).to_bytes(2, 'big') + b'z' * 300)
            self.assertEqual(client.recv(2), 'abc' + 'z' * 300)
        finally:
            left.close()
            right.close()

    @unittest.skipUnless(Path('/Applications/Google Chrome.app').exists() or __import__('shutil').which('chromium'),
                         'needs Chrome or Chromium')
    def test_chatgpt_driver_asks_a_fake_chatgpt_page_in_a_real_browser(self):
        import shutil
        import desktop_chatgpt as dc

        chrome = shutil.which('chromium') or '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome'
        page_dir = Path(__file__).with_name('fake_chatgpt')
        with tempfile.TemporaryDirectory() as profile:
            server = subprocess.Popen([sys.executable, '-m', 'http.server', '8798', '--bind', '127.0.0.1'],
                                      cwd=page_dir, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            browser = subprocess.Popen([chrome, '--headless=new', f'--user-data-dir={profile}', '--remote-debugging-port=9332',
                                        '--remote-debugging-address=127.0.0.1', '--no-first-run', 'about:blank'],
                                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            try:
                with patch.object(dc, 'PORT', 9332), patch.object(dc, 'HOME_PAGE', 'http://127.0.0.1:8798/'):
                    deadline = time.monotonic() + 20
                    while not dc.browser_up() and time.monotonic() < deadline:
                        time.sleep(.3)
                    result = dc.submit(macros.format_prompt('What is 17 times 23?'))
                    self.assertEqual(result['state'], 'returned', result)
                    self.assertIn('391', result['answer'])
                    self.assertIn('What is 17 times 23?', result['answer'])
                    self.assertTrue(dc.draft('Just a draft.'))
                    self.assertTrue(dc.status()['composer'])
            finally:
                browser.terminate()
                server.terminate()
                browser.wait(10)
                server.wait(10)

    def test_automatic_handoff_sends_once_and_does_not_retry_an_uncertain_click(self):
        request = {'name': 'agent', 'id': '1' * 32, 'prompt': 'Test light.', 'auto_send': True}
        uncertain = {**request, 'id': '2' * 32}
        manual = {'name': 'agent', 'id': '3' * 32, 'prompt': 'Previous queued item.'}
        with (tempfile.TemporaryDirectory() as folder, patch.object(macros, 'QUEUE', Path(folder)),
              patch.object(macros.desktop_chatgpt, 'submit', return_value={'state': 'returned', 'answer': 'Good.'}) as send):
            for item in (request, uncertain, manual):
                macros.enqueue(item)
            path = macros.job_path(uncertain['id'])
            macros.write_job(path, {**macros.read_job(path.stem), 'state': 'sending'})
            macros.send_pending()
            macros.enqueue(request)
            macros.send_pending()
            send.assert_called_once_with(macros.format_prompt(request['prompt']), mode=None)
            self.assertEqual(macros.handoff_status(request['id']), {'state': 'returned', 'answer': 'Good.'})
            self.assertEqual(macros.handoff_status(uncertain['id'])['state'], 'send_unverified')
            self.assertEqual(macros.handoff_status(manual['id'])['state'], 'queued')

    def test_speech_streams_to_the_pi_speaker_as_it_is_made(self):
        from core.devices.robot import Robot
        with tempfile.TemporaryDirectory() as folder, socket.socket() as reservation:
            reservation.bind(('127.0.0.1', 0))
            port = reservation.getsockname()[1]
            reservation.close()
            root = Path(__file__).resolve().parent.parent
            tools_dir, heard = Path(folder) / 'bin', Path(folder) / 'heard.pcm'
            tools_dir.mkdir()
            # Stand-ins for PipeWire's players: pw-cat keeps whatever it is given.
            (tools_dir / 'pw-cat').write_text(f'#!/bin/sh\ncat > {heard}\n')
            (tools_dir / 'pw-play').write_text('#!/bin/sh\nexit 0\n')
            for tool in tools_dir.iterdir():
                tool.chmod(0o755)
            home = Path(folder) / 'pi'
            env = dict(os.environ, HOME=folder, BITCH_PI_HOME=str(home), BITCH_PI_SPEAKER='default',
                       PATH=f'{tools_dir}:{os.environ["PATH"]}', PYTHONPATH=str(root / 'testing' / 'fakes'))
            process = subprocess.Popen([sys.executable, '-c', f'import brain; brain.PORT={port}; brain.listen()'],
                                       cwd=root, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            self.addCleanup(lambda: (process.terminate(), process.wait(timeout=5)) if process.poll() is None else None)
            for _ in range(40):
                try:
                    with socket.create_connection(('127.0.0.1', port), 0.1):
                        break
                except OSError:
                    time.sleep(0.1)
            key = (home / 'robot.key').read_text()
            robot = Robot()
            with patch.dict(config.stored, {'robot_host': f'127.0.0.1:{port}', 'robot_key': key}):
                ping = robot.request('ping')
                self.assertTrue(ping['speak_stream'])
                robot.online, robot.streams = True, True
                pieces = [bytes([n]) * 4800 for n in range(1, 6)]

                def slowly():
                    for piece in pieces:
                        time.sleep(.05)   # as the voice model writes it
                        yield piece
                self.assertTrue(robot.speak_stream(slowly()))
                robot.streaming[0].join(5)
                deadline = time.monotonic() + 3
                while (not heard.exists() or heard.stat().st_size < 24000) and time.monotonic() < deadline:
                    time.sleep(.05)
                self.assertEqual(heard.read_bytes(), b''.join(pieces))
                # Hushed mid-reply (someone talked over BITCH): both ends stop promptly.
                def endless():
                    while True:
                        time.sleep(.02)
                        yield b'\x01\x00' * 480
                self.assertTrue(robot.speak_stream(endless()))
                time.sleep(.3)
                thread = robot.streaming[0]
                robot.hush()
                thread.join(3)
                self.assertFalse(thread.is_alive())
                self.assertEqual(robot.request('playback')['playing'], False)
                # A Pi without streaming: the Mac falls back to sending the whole reply.
                robot.streams = False
                self.assertFalse(robot.speak_stream(iter([b'xx'])))

    def test_paired_protocol_motion_idle_and_local_inbox(self):
        with tempfile.TemporaryDirectory() as folder, socket.socket() as reservation:
            reservation.bind(('127.0.0.1', 0))
            port = reservation.getsockname()[1]
            reservation.close()
            root = Path(__file__).resolve().parent.parent
            states = Path(folder) / 'servo.log'
            home = Path(folder) / 'pi'
            env = dict(os.environ, HOME=folder, BITCH_PI_HOME=str(home), FAKE_SERVO_LOG=str(states),
                       PYTHONPATH=str(root / 'testing' / 'fakes'))
            process = subprocess.Popen([sys.executable, '-c', f'import brain; brain.PORT={port}; brain.listen()'],
                                       cwd=root, env=env, stdout=subprocess.DEVNULL)
            def cleanup():
                if process.poll() is None:
                    process.terminate()
                    process.wait(timeout=5)

            self.addCleanup(cleanup)
            for _ in range(40):
                try:
                    with socket.create_connection(('127.0.0.1', port), 0.1):
                        break
                except OSError:
                    time.sleep(0.1)
            key = (home / 'robot.key').read_text()
            self.assertRegex(key, re.compile(r'^[a-zA-Z0-9_-]+$'))

            def request(path, data=None, paired=True):
                headers = {'Authorization': f'Bearer {key}'} if paired else {}
                req = urllib.request.Request(f'http://127.0.0.1:{port}' + path,
                                             data=json.dumps(data).encode() if data is not None else None, headers=headers)
                try:
                    with urllib.request.urlopen(req, timeout=2) as response:
                        return response.status, json.load(response)
                except urllib.error.HTTPError as error:
                    return error.code, json.load(error)

            self.assertEqual(request('/ping', paired=False)[0], 401)
            self.assertEqual(request('/ping')[1]['protocol'], 1)
            self.assertEqual(request('/ping')[1]['performance'], 3)
            self.assertTrue(request('/ping')[1]['joint_attention'])
            self.assertEqual(request('/look', {'mode': 'speak-upbeat', 'accent': 2})[0], 400)
            self.assertEqual(request('/ping')[1]['gestures'], 1)
            self.assertEqual(request('/look', {'mode': 'speaking', 'accent': .4, 'tilt': .3, 'lean': -.1})[0], 200)
            self.assertEqual(request('/look', {'mode': 'speaking', 'tilt': 2})[0], 400)
            self.assertEqual(request('/hear?text=dance')[0], 404)
            self.assertFalse(states.exists())
            self.assertEqual(request('/look', {'mode': 'watch', 'base': float('nan')})[0], 400)
            self.assertEqual(request('/look', {'mode': 'look-target', 'base': 9})[0], 200)
            time.sleep(2.7)
            self.assertTrue(0.8 <= request('/look', {'mode': 'park'})[1]['base'] <= 0.9)   # clamped to BASE
            self.assertTrue(states.exists())
            # senses.py: an empty gaze only asks if the Pi is making sound; a real one steers the body
            asked = request('/gaze', {})
            self.assertEqual(asked[0], 200)
            self.assertFalse(asked[1]['busy'])
            self.assertEqual(request('/gaze', {'base': .3, 'neck': -.7, 'lean': 2})[0], 400)
            for _ in range(40):
                request('/gaze', {'base': -.4, 'neck': -.6, 'lean': 0})
                time.sleep(.06)
            self.assertLess(request('/gaze', {})[1]['base'], -.2)   # the Pi's eyes turned it, with no Mac look
            record = {'name': 'agent', 'id': 'b' * 32, 'prompt': 'Read the calendar.'}
            self.assertEqual(request('/macro', record)[0], 200)
            self.assertEqual(request('/macro', record)[0], 200)
            self.assertEqual(request('/macro', {**record, 'prompt': 'Different'})[0], 400)
            jobs = list((home / 'macros').glob('*.json'))
            self.assertEqual(len(jobs), 1)
            self.assertEqual(json.loads(jobs[0].read_text())['prompt'], record['prompt'])
            base = f'http://127.0.0.1:{port}'
            path = '/macro/status?id=' + record['id']
            self.assertEqual(request(path)[1]['state'], 'queued')
            self.assertEqual(request(path, paired=False)[0], 401)
            with urllib.request.urlopen(base + '/inbox', timeout=2) as response:
                self.assertIn(b'Read the calendar.', response.read())
            def inbox(action, origin, **extra):
                form = urlencode({'id': record['id'], 'action': action, **extra})
                req = urllib.request.Request(base + '/inbox', data=form.encode(), headers={'Origin': origin})
                try:
                    with urllib.request.urlopen(req, timeout=2) as response:
                        return response.status
                except urllib.error.HTTPError as error:
                    return error.code
            self.assertEqual(inbox('prepare', 'http://external.invalid'), 403)
            self.assertEqual(inbox('return', base, answer='Too early.'), 400)
            self.assertEqual(inbox('prepare', base), 200)
            self.assertEqual(request(path)[1]['state'], 'ready')
            self.assertEqual(inbox('return', base, answer='A test answer <with brackets>.'), 200)
            self.assertEqual(request(path)[1], {'state': 'returned', 'answer': 'A test answer <with brackets>.'})
            with urllib.request.urlopen(base + '/inbox', timeout=2) as response:
                self.assertIn(b'&lt;with brackets&gt;', response.read())
            self.assertEqual(inbox('return', base, answer='Duplicate.'), 400)
            show = {'name': 'routine', 'id': 'e' * 32, 'volume': 0,
                    'steps': [{'op': 'gesture', 'style': 'bow', 'seconds': 1.3}]}
            self.assertEqual(request('/show', show, paired=False)[0], 401)
            self.assertEqual(request('/show', {**show, 'steps': [{'op': 'shell'}]})[0], 400)
            self.assertEqual(request('/show', show)[1]['state'], 'queued')
            self.assertEqual(request('/show', show)[1]['state'], 'queued')
            after = time.monotonic() + 1.
            while time.monotonic() < after and request('/show')[1]['state'] == 'preparing':
                time.sleep(.02)
            self.assertEqual(request('/show')[1]['state'], 'playing')
            self.assertTrue(request('/ping')[1]['show_active'])
            self.assertEqual(request('/stop', {})[0], 200)
            self.assertEqual(request('/show')[1]['state'], 'stopped')
            self.assertFalse(request('/ping')[1]['show_active'])
            cleanup()

    def test_rejects_arbitrary_macro_names_and_paths(self):
        with self.assertRaises(ValueError):
            macros.enqueue({'id': 'a' * 32, 'name': 'shell', 'prompt': 'anything'})
        with self.assertRaises(ValueError):
            macros.job_path('../../settings')
