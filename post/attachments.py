"""Вложения постов. Типы определяем по содержимому, имя и MIME клиента не используем."""
from dataclasses import dataclass
from io import BytesIO
from uuid import uuid4

import av
from av.error import FFmpegError
from av.stream import Disposition
from django.core.exceptions import ValidationError
from django.core.files.base import ContentFile

from .media import ACCEPT, MAX_UPLOAD_BYTES, MAX_UPLOAD_MB, process_post_image
from .models import Image

MEDIA_ACCEPT = (
	f'{ACCEPT},video/mp4,video/webm,audio/mpeg,audio/mp4,audio/x-m4a,audio/webm,'
	'audio/ogg,audio/wav,audio/x-wav,audio/flac,.mp4,.webm,.mp3,.m4a,.ogg,.wav,.flac'
)
# Входной контейнер → разрешённые кодеки видео и аудио.
CODECS = {
	'mp4': ({'h264', 'av1'}, {'aac'}),
	'webm': ({'vp8', 'vp9', 'av1'}, {'opus', 'vorbis'}),
	'mp3': (set(), {'mp3', 'mp3float'}),
	'ogg': (set(), {'opus', 'vorbis'}),
	'wav': (set(), {'pcm_u8', 'pcm_s16le', 'pcm_s24le', 'pcm_s32le', 'pcm_f32le'}),
	'flac': (set(), {'flac'}),
}


@dataclass
class Attachment:
	content: ContentFile
	kind: Image.Kind
	width: int | None = None
	height: int | None = None


def _container(header):
	# Не даём FFmpeg автоматически выбирать демультиплексор, например для плейлистов.
	if header[4:8] == b'ftyp':
		return 'mp4'
	if header.startswith(b'\x1aE\xdf\xa3'):
		return 'webm'
	if header.startswith(b'OggS'):
		return 'ogg'
	if header.startswith(b'RIFF') and header[8:12] == b'WAVE':
		return 'wav'
	if header.startswith(b'fLaC'):
		return 'flac'
	if header.startswith((b'ID3', b'\xff\xfb', b'\xff\xf3', b'\xff\xf2', b'\xff\xfa')):
		return 'mp3'
	return None


def _remux(upload: BytesIO, container: str):
	"""Пишем только проверенные дорожки, без обложек, тегов и произвольных хвостов файла."""
	video_codecs, audio_codecs = CODECS[container]
	buffer = BytesIO()
	options = {'protocol_whitelist': 'pipe', 'max_streams': '16', 'max_pixels': str(4096 * 2160)}
	with av.open(upload, 'r', format=container, options=options, timeout=5) as source:
		video = next((s for s in source.streams.video if not s.disposition & Disposition.attached_pic), None)
		audio = next(iter(source.streams.audio), None)
		if not (video or audio):
			raise ValueError
		if video and (video.cctx.name not in video_codecs or not 0 < video.cctx.width * video.cctx.height <= 4096 * 2160):
			raise ValueError
		if audio and audio.cctx.name not in audio_codecs:
			raise ValueError
		streams = [stream for stream in (video, audio) if stream]
		with av.open(buffer, 'w', format=container) as output:
			targets = {s.index: output.add_stream_from_template(s) for s in streams}
			# Одного заголовка недостаточно. Проверяем декодирование первого кадра каждой дорожки.
			pending = set(targets)
			for packet in source.demux(*streams):
				if packet.stream is None:
					raise ValueError
				index = packet.stream.index
				if index in pending and packet.decode():
					pending.remove(index)
				if packet.is_corrupt:
					raise ValueError
				if packet.dts is None:
					continue
				packet.stream = targets[index]
				output.mux(packet)
				if buffer.tell() > 2 * MAX_UPLOAD_BYTES:
					raise ValueError
			if pending:
				raise ValueError

	suffix = 'm4a' if container == 'mp4' and not video else container
	content = ContentFile(buffer.getvalue(), name=f'{uuid4().hex}.{suffix}')
	if video:
		return Attachment(content, Image.Kind.VIDEO, video.cctx.width, video.cctx.height)
	return Attachment(content, Image.Kind.AUDIO)


def process_attachment(upload):
	if upload.size > MAX_UPLOAD_BYTES:
		raise ValidationError(f'Файл «{upload.name}» больше {MAX_UPLOAD_MB} МБ.')
	upload.seek(0)
	header = upload.read(12)
	upload.seek(0)
	container = _container(header)
	if container:
		try:
			return _remux(BytesIO(upload.read()), container)
		except (FFmpegError, ValueError, OSError, OverflowError):
			raise ValidationError(f'«{upload.name}»: файл повреждён или кодек не поддерживается.') from None

	image = process_post_image(upload)
	# Для GIF сохраняем длительность кадров и прозрачность через анимированный WebP.
	kind = Image.Kind.GIF if header.startswith((b'GIF87a', b'GIF89a')) else Image.Kind.IMAGE
	return Attachment(image.content, kind, image.width, image.height)
