import { syncModalOpen } from './modal.js';

// ---------- Просмотр вложений ----------
const lightbox = { items: [], index: 0, opener: null };
export const lightboxEl = () => document.getElementById('lightbox');

function clearPreview(box) {
	for (const player of box.querySelectorAll('video, audio')) {
		if (player.hidden) continue;
		player.pause();
		player.removeAttribute('src');
		player.load();
		player.hidden = true;
	}
	const img = box.querySelector('[data-lightbox-img]');
	img.removeAttribute('src');
	img.hidden = true;
}

function showLightboxItem() {
	const box = lightboxEl();
	const item = lightbox.items[lightbox.index];
	clearPreview(box);
	const playable = item.kind === 'video' || item.kind === 'audio';
	const preview = box.querySelector('[data-lightbox-' + (playable ? item.kind : 'img') + ']');
	preview.hidden = false;
	preview.src = item.src;
	if (playable) {
		preview.setAttribute('aria-label', item.alt || item.label);
		preview.play().catch(() => {}); // Браузер может потребовать нажатие Play.
	} else {
		preview.alt = item.alt;
	}
	const caption = box.querySelector('[data-lightbox-caption]');
	caption.textContent = item.described ? item.alt : '';
	caption.hidden = !item.described;
	const many = lightbox.items.length > 1;
	box.querySelectorAll('[data-lightbox-step]').forEach((btn) => { btn.hidden = !many; });
	box.querySelector('[data-lightbox-count]').textContent = many ? (lightbox.index + 1) + ' / ' + lightbox.items.length : '';
}

export function openLightbox(link) {
	const box = lightboxEl();
	const gallery = link.closest('[data-gallery]');
	if (!box || !gallery) return false;
	const links = Array.from(gallery.querySelectorAll('[data-lightbox]'));
	lightbox.items = links.map((a) => ({
		src: a.href,
		kind: a.dataset.kind,
		label: a.getAttribute('aria-label'),
		alt: a.dataset.alt ?? a.querySelector('img').alt,
		described: Boolean(a.dataset.alt),
	}));
	lightbox.index = links.indexOf(link);
	lightbox.opener = link;
	showLightboxItem();
	box.hidden = false;
	syncModalOpen();
	box.querySelector('[data-lightbox-close]').focus();
	return true;
}

export function stepLightbox(delta) {
	const n = lightbox.items.length;
	if (n < 2) return;
	lightbox.index = (lightbox.index + delta + n) % n;
	showLightboxItem();
}

export function closeLightbox() {
	const box = lightboxEl();
	if (!box || box.hidden) return false;
	box.hidden = true;
	clearPreview(box);
	syncModalOpen();
	if (lightbox.opener) lightbox.opener.focus();
	return true;
}
