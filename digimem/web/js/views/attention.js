// One inbox for everything waiting on a person, across every run.

import { api } from '../api.js';
import { button, card, h, replace } from '../dom.js';
import { plural, when } from '../format.js';
import * as notify from '../notify.js';

export function create({ go, refresh }) {
  const element = h('section', { class: 'screen' });
  const body = h('div', {});
  const lead = h('p', { class: 'lead' }, 'DigiMem keeps syncing everything else.');

  element.append(h('h1', {}, 'Needs attention'), lead, body);

  // Say what is actually waiting: faces, tags, or both.
  function leadFor(faces, tags) {
    const what = faces && tags ? 'These' : faces ? 'These faces' : 'These tags';
    return `DigiMem keeps syncing everything else. ${what} need you.`;
  }

  function section(title, description, total, noun, target) {
    return card(h('div', { class: 'row' },
      h('div', {}, h('h3', {}, title), h('div', { class: 'muted' }, description)),
      h('div', { class: 'row-tight' },
        h('span', { class: 'count' }, plural(total, noun, `${noun}s`)),
        button('Review', { class: 'button button-primary', onClick: () => go(target) }))));
  }

  // Nothing to review one by one: the fix is a shorter name in digiKam, so
  // the names themselves are the whole story.
  function longTags(tags) {
    const message = h('p', { class: 'message', role: 'status' });
    return card(
      h('div', { class: 'row' },
        h('div', {},
          h('h3', {}, 'Tags too long for Memories'),
          h('div', { class: 'muted' },
            'Nextcloud keeps tag names up to 64 characters, so these stay out of '
            + 'Memories. Shorten one in digiKam and the next sync sends it.')),
        h('span', { class: 'count' }, plural(tags.length, 'tag', 'tags'))),
      h('ul', { class: 'result-list' },
        ...tags.map((tag) => h('li', {},
          h('span', { class: 'tag-name' }, tag.name),
          h('strong', {}, plural(tag.photos, 'photo', 'photos'))))),
      h('div', { class: 'actions' },
        button('Leave them out', {
          onClick: async () => {
            try {
              await api.post('/api/tags/too-long/dismiss', {});
              await load();
              await refresh();
            } catch (error) {
              message.textContent = error.message;
              message.className = 'message error';
            }
          },
        })),
      message);
  }

  async function load() {
    try {
      const inbox = await api.get('/api/attention');
      const faces = Boolean(inbox.conflict_count || inbox.failure_count || inbox.issue_count);
      lead.textContent = inbox.total
        ? leadFor(faces, Boolean(inbox.long_tag_count))
        : 'DigiMem keeps syncing everything else.';
      if (!inbox.total) {
        replace(body, card(
          h('p', { class: 'completion-mark', 'aria-hidden': 'true' }, '✓'),
          h('h3', {}, 'Nothing is waiting'),
          h('p', { class: 'muted' }, 'Every face DigiMem found agrees in both libraries.')));
        return;
      }
      const newest = inbox.conflicts[0];
      const parts = [];
      if (inbox.conflict_count) {
        parts.push(section(
          'Different names',
          `The same face has a different name in digiKam and Memories.${
            newest ? ` Newest from ${when(newest.run_started_at)}.` : ''}`,
          inbox.conflict_count, 'face', '/attention/conflicts'));
      }
      if (inbox.failure_count) {
        parts.push(section(
          "Couldn't be added",
          'Memories rejected these faces. Adjust the box, or keep them in digiKam only.',
          inbox.failure_count, 'face', '/attention/failures'));
      }
      if (inbox.issue_count) {
        parts.push(section(
          'Face boxes that look wrong',
          'digiKam has a person tagged twice in one photo, or a box drawn inside '
          + "someone else's. These cannot sync cleanly until they are sorted out.",
          inbox.issue_count, 'photo', '/attention/library'));
      }
      if (inbox.long_tag_count) {
        parts.push(longTags(inbox.long_tags));
      }
      if (notify.supported() && notify.permission() === 'default') {
        parts.push(card(h('div', { class: 'row' },
          h('div', {},
            h('h3', {}, 'Get told when this happens'),
            h('div', { class: 'muted' },
              'DigiMem can notify you while this window is behind another one.')),
          button('Turn on notifications', {
            onClick: async () => { await notify.request(); await load(); await refresh(); },
          }))));
      }
      if (faces) {
        parts.push(h('p', { class: 'note' },
          'Faces you keep in one library are remembered. They are not offered again unless their name or box changes.'));
      }
      replace(body, ...parts);
    } catch (error) {
      replace(body, h('p', { class: 'message error' }, error.message));
    }
  }

  return { element, enter: load };
}
