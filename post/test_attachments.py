import wave
from io import BytesIO

import av
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from PIL import Image as PILImage

from accounts.models import CustomUser
from azzb.testing import ACTIVE, use_temporary_media

from .media import MAX_UPLOAD_BYTES
from .models import Post
from .tests import HTMX, make_upload


def audio_upload():
	buffer = BytesIO()
	with wave.open(buffer, 'wb') as audio:
		audio.setparams((1, 2, 8000, 0, 'NONE', ''))
		audio.writeframes(bytes(1600))
	return SimpleUploadedFile('sound.wav', buffer.getvalue(), 'audio/wav')


def video_upload():
	buffer = BytesIO()
	with av.open(buffer, 'w', format='mp4') as output:
		video = output.add_stream('libx264', rate=25)
		video.cctx.width, video.cctx.height = 64, 48
		video.cctx.pix_fmt = 'yuv420p'
		frame = av.VideoFrame.from_image(PILImage.new('RGB', (64, 48)))
		output.mux(video.encode(frame))
		output.mux(video.encode())
	# Расширение и MIME не должны определять тип сохранённого файла.
	return SimpleUploadedFile('image.png', buffer.getvalue(), 'image/png')


class AttachmentTests(TestCase):
	def setUp(self):
		use_temporary_media(self)
		self.client.force_login(CustomUser.objects.create_user('media', 'media@example.com', password=None, **ACTIVE))

	def test_mixed_post_without_text(self):
		gif = make_upload(
			'loop.gif', fmt='GIF', save_all=True, duration=[100, 150],
			append_images=[PILImage.new('RGB', (64, 48), 'blue')],
		)
		files = [audio_upload(), video_upload(), gif, *(make_upload() for _ in range(6))]
		alts = [f'Подпись {n}' for n in range(9)]
		response = self.client.post('/compose/', {'images': files, 'alt': alts}, headers=HTMX)
		self.assertContains(response, 'data-lightbox=', count=9)
		self.assertContains(response, 'data-kind="video"', count=1)
		self.assertContains(response, 'data-alt="Подпись 8"')
		post = Post.objects.get()
		items = list(post.images.all())
		self.assertEqual([item.kind for item in items], ['audio', 'video', 'gif', *(['image'] * 6)])
		self.assertEqual([item.alt for item in items], alts)
		self.assertEqual((items[1].width, items[1].height), (64, 48))
		for item in items[:2]:
			with item.file.open() as file, av.open(BytesIO(file.read()), 'r') as media:
				self.assertFalse(next(media.decode()).is_corrupt)
		with items[2].file.open() as file, PILImage.open(file) as animation:
			self.assertEqual(getattr(animation, 'n_frames', 1), 2)
		detail = self.client.get(f'/p/{post.pk}/')
		self.assertNotContains(detail, f'<img src="{items[0].file.url}"')
		self.assertNotContains(detail, f'property="og:image" content="http://testserver{items[0].file.url}"')

	def test_api_accepts_audio_only_and_rejects_tenth_file(self):
		response = self.client.post('/api/new-post/', {'images': [audio_upload()]})
		self.assertContains(response, 'data-kind="audio"')
		response = self.client.post('/api/new-post/', {'images': [audio_upload() for _ in range(10)]})
		self.assertEqual(response.status_code, 400)
		self.assertIn('9 вложений', response.json()['errors'][0])
		self.assertEqual(Post.objects.count(), 1)

	def test_broken_or_oversized_file_rejects_whole_batch(self):
		for file in (
			SimpleUploadedFile('clip.mp4', b'\x00\x00\x00\x14ftypisom', 'video/mp4'),
			SimpleUploadedFile('fake.mp3', b'<html>fake</html>', 'audio/mpeg'),
			SimpleUploadedFile('big.wav', bytes(MAX_UPLOAD_BYTES + 1), 'audio/wav'),
		):
			with self.subTest(file=file.name):
				response = self.client.post('/api/new-post/', {'images': [make_upload(), file]})
				self.assertEqual(response.status_code, 400)
				self.assertIn(file.name, response.json()['errors'][0])
				self.assertFalse(Post.objects.exists())

	def test_poll_rejects_audio(self):
		response = self.client.post('/compose/', {
			'text': 'Вопрос', 'images': [audio_upload()], 'poll_option': ['А', 'Б'], 'poll_duration': '24',
		}, headers=HTMX)
		self.assertEqual(response.status_code, 400)
		self.assertFalse(Post.objects.exists())
