// First run, and the same form whenever a library needs changing.

import { api } from '../api.js';
import { button, card, h, replace } from '../dom.js';
import { collectionPlace, photosFolder, plural } from '../format.js';

export function create({ go, refresh }) {
  const element = h('section', { class: 'screen' });
  const body = h('div', {});
  element.append(body);

  function field(label, input, { hint = null, wide = false } = {}) {
    return h('label', { class: `field ${wide ? 'wide' : ''}` }, label, input,
      hint ? h('small', {}, hint) : null);
  }

  function showForm(settings) {
    const library = h('input', {
      class: 'input', value: settings.digikam_library || '',
      placeholder: '/home/you/Photos', autocomplete: 'off',
    });
    const url = h('input', {
      class: 'input', type: 'url', value: settings.nextcloud_url || '',
      placeholder: 'https://cloud.example.com',
    });
    const user = h('input', {
      class: 'input', value: settings.nc_user || '', autocomplete: 'username',
    });
    const password = h('input', {
      class: 'input', type: 'password', autocomplete: 'current-password',
    });
    const photos = h('input', { class: 'input', value: photosFolder(settings.nc_photos_path) });
    const collections = h('div', {});
    const found = h('div', { class: 'inline-result', role: 'status' });
    const message = h('p', { class: 'message', role: 'status' });
    const install = h('div', {});

    // The box for each collection, and the library they were read from.
    let folderInputs = [];
    let folderLibrary = null;
    let foldersRequired = false;
    let loadingCollections = false;
    let latestLoad = 0;

    const saveHint = h('p', { class: 'message', role: 'status' });
    const saveButton = button('Save and continue', {
      class: 'button button-primary', onClick: save,
    });

    const payload = () => ({
      digikam_library: library.value.trim(),
      nextcloud_url: url.value.trim(),
      nc_user: user.value.trim(),
      password: password.value,
      nc_photos_path: photos.value.trim(),
      ...(folderLibrary === library.value.trim() ? {
        nc_collection_folders: Object.fromEntries(
          folderInputs.map(([id, input]) => [id, input.value.trim()])),
      } : {}),
    });

    function updateSave() {
      const missing = foldersRequired
        && folderInputs.some(([, input]) => !input.value.trim());
      saveButton.disabled = loadingCollections || missing;
      saveHint.textContent = missing
        ? 'Enter a folder for every digiKam collection before saving.' : '';
    }

    function collectionField({ id, label, folder }) {
      // Null is a collection nobody has been asked about yet. Empty is one
      // that was put in the photos folder itself, which is typed as "/".
      const input = h('input', {
        class: 'input', value: folder === null ? '' : folder || '/',
        autocomplete: 'off', required: true,
      });
      const place = h('small', {});
      const show = () => {
        place.textContent = input.value.trim()
          ? `In Nextcloud: ${collectionPlace(photos.value, input.value)}`
          : 'Not set yet';
        updateSave();
      };
      input.addEventListener('input', show);
      return { id, input, show, element: h('label', { class: 'field' }, label, input, place) };
    }

    let showPlaces = () => {};
    photos.addEventListener('input', () => showPlaces());

    async function loadCollections() {
      const wanted = library.value.trim();
      if (wanted === folderLibrary) return;
      const load = ++latestLoad;
      folderInputs = [];
      folderLibrary = null;
      foldersRequired = false;
      showPlaces = () => {};
      replace(collections);
      loadingCollections = Boolean(wanted);
      updateSave();
      if (!wanted) return;
      let list = null;
      try {
        ({ collections: list } = await api.post(
          '/api/digikam/collections', { digikam_library: wanted }));
      } catch (_) {
        // Not a digiKam library, or not yet. Testing or saving says so.
      }
      // Another library was entered meanwhile, and its own answer is coming.
      if (load !== latestLoad) return;
      loadingCollections = false;
      if (list && list.length) {
        const fields = list.map(collectionField);
        folderLibrary = wanted;
        folderInputs = fields.map(({ id, input }) => [id, input]);
        // One collection is simply the photos folder, so there is nothing to ask.
        foldersRequired = list.length > 1 || Boolean(list[0].folder);
        if (foldersRequired) {
          showPlaces = () => fields.forEach(({ show }) => show());
          showPlaces();
          replace(collections, card(
            h('div', { class: 'row-start' },
              h('span', { class: 'iconbox', 'aria-hidden': 'true' }, '▤'),
              h('div', {}, h('h3', {}, 'Collection folders'),
                h('div', { class: 'muted' },
                  `digiKam has ${plural(list.length, 'collection', 'collections')}. `
                  + 'Enter the Nextcloud folder each one is in, starting from the photos '
                  + 'folder. Enter / if its photos are directly in the photos folder.'))),
            h('div', { class: 'fields' }, ...fields.map(({ element: row }) => row))));
        }
      }
      updateSave();
    }

    library.addEventListener('change', loadCollections);

    function link(text, href, cls) {
      if (!href) return null;
      return h('a', { class: cls, href, target: '_blank', rel: 'noopener' }, text);
    }

    function showRequirements(result) {
      replace(install);
      if (result.ready) return;
      if (!result.recognize_installed) {
        install.appendChild(card(
          h('h3', {}, 'Recognize is not installed in Nextcloud'),
          h('p', { class: 'muted' },
            'DigiMem needs the Recognize app enabled for your account before it can read faces.'),
          h('div', { class: 'row-tight' },
            link('Get Recognize', result.recognize_install_url, 'button button-primary'),
            button('Check again', { onClick: test }))));
        return;
      }
      // The app answers with its own account of what it has turned off and
      // why. Saying "install or update it" over the top of that sends people
      // to reinstall an app that is already current, which is what happens
      // when Recognize is the thing that moved.
      if (result.face_sync_reason) {
        const version = result.recognize_version
          ? ` Recognize on the server is ${result.recognize_version}.` : '';
        install.appendChild(card(
          h('h3', {}, 'The digiKam Face Sync app cannot do everything DigiMem needs'),
          h('p', { class: 'muted' },
            `The app is installed and answering. It reports: ${result.face_sync_reason}.${version}`),
          h('p', { class: 'muted' },
            'Syncing names still works. Creating new face boxes in Memories does not.'),
          h('div', { class: 'row-tight' },
            link('What to do about it', result.docs_url, 'button button-primary'),
            button('Check again', { onClick: test }))));
        return;
      }
      install.appendChild(card(
        h('h3', {}, 'The digiKam Face Sync app in Nextcloud needs installing or updating'),
        h('p', { class: 'muted' },
          'Recognize is working, but the companion app is missing a feature DigiMem needs.'),
        h('div', { class: 'row-tight' },
          link('Get digiKam Face Sync', result.install_url, 'button button-primary'),
          link('Installing it by hand', result.docs_url, 'button button-quiet'),
          button('Check again', { onClick: test }))));
    }

    async function test() {
      message.textContent = 'Checking…';
      message.className = 'message';
      try {
        const result = await api.post('/api/connection/test', payload());
        showRequirements(result);
        message.textContent = result.ready
          ? 'Both libraries are reachable.'
          : 'Nextcloud answered, but something still needs installing.';
        message.className = `message ${result.ready ? 'success' : ''}`;
      } catch (error) {
        replace(install);
        message.textContent = error.message;
        message.className = 'message error';
      }
    }

    async function save() {
      message.textContent = 'Saving…';
      message.className = 'message';
      try {
        const result = await api.post('/api/settings', payload());
        if (!result.ready) {
          showRequirements(result);
          message.textContent = 'Nextcloud answered, but something still needs installing.';
          message.className = 'message';
          return;
        }
        await refresh();
        showFinish(result.settings || settings);
      } catch (error) {
        message.textContent = error.message;
        message.className = 'message error';
      }
    }

    replace(body,
      h('h1', {}, 'Connect your photo libraries'),
      h('p', { class: 'lead' }, 'You only need to do this once. DigiMem saves these settings on this computer.'),
      card(
        h('div', { class: 'row-start' },
          h('span', { class: 'iconbox', 'aria-hidden': 'true' }, '▣'),
          h('div', {}, h('h3', {}, 'digiKam library'),
            h('div', { class: 'muted' }, 'The folder holding digikam4.db.'))),
        h('div', { class: 'field-action' }, library,
          button('Find it for me', {
            onClick: async () => {
              try {
                const { databases } = await api.get('/api/digikam/discover');
                if (!databases.length) {
                  found.textContent = 'No digiKam database was found automatically.';
                  return;
                }
                library.value = databases[0].replace(/\/digikam4\.db$/, '');
                found.textContent = `Found ${databases[0]}`;
                await loadCollections();
              } catch (error) {
                found.textContent = error.message;
              }
            },
          })),
        found),
      card(
        h('div', { class: 'row-start' },
          h('span', { class: 'iconbox', 'aria-hidden': 'true' }, '☁'),
          h('div', {}, h('h3', {}, 'Nextcloud'),
            h('div', { class: 'muted' }, 'Use an app password. Your normal password is not needed.'))),
        h('div', { class: 'fields' },
          field('Nextcloud address', url, { wide: true }),
          field('Username', user),
          field('App password', password, {
            hint: settings.has_password ? 'Leave blank to keep the saved password.' : null,
          }),
          field('Photos folder in Nextcloud', photos, { wide: true }))),
      collections,
      install, message, saveHint,
      h('div', { class: 'actions' },
        button('Test connection', { onClick: test }),
        saveButton));
    loadCollections();
  }

  function showFinish(settings) {
    const automatic = h('input', { type: 'checkbox', checked: true });
    const atLogin = h('input', { type: 'checkbox', checked: true });
    const message = h('p', { class: 'message', role: 'status' });

    replace(body,
      h('h1', {}, "You're connected"),
      h('p', { class: 'lead' }, 'Last step. DigiMem can keep both libraries in step on its own.'),
      card(
        h('div', { class: 'lib-row' },
          h('span', { 'aria-hidden': 'true' }, '▣'), h('span', {}, 'digiKam'),
          h('span', { class: 'lib-detail' }, settings.digikam_library || ''),
          h('span', { class: 'pill is-good' }, 'found')),
        h('div', { class: 'lib-row' },
          h('span', { 'aria-hidden': 'true' }, '☁'), h('span', {}, 'Nextcloud'),
          h('span', { class: 'lib-detail' },
            `${settings.nextcloud_url || ''} · ${settings.nc_user || ''}`),
          h('span', { class: 'pill is-good' }, 'connected'))),
      card(
        h('label', { class: 'check' }, automatic,
          h('span', {},
            h('strong', {}, 'Keep both libraries in sync automatically'),
            h('small', {},
              'DigiMem checks for changes in the background, waits until digiKam is closed before changing it, and only asks you when two names disagree.'))),
        h('label', { class: 'check' }, atLogin,
          h('span', {},
            h('strong', {}, 'Start DigiMem when I log in'),
            h('small', {}, 'Without this, syncing only happens while DigiMem is running.')))),
      message,
      h('div', { class: 'actions' },
        button('Finish', {
          class: 'button button-primary',
          onClick: async () => {
            message.textContent = 'Saving…';
            message.className = 'message';
            try {
              await api.post('/api/settings/automation', { enabled: automatic.checked });
              if (atLogin.checked) {
                await api.post('/api/service/autostart', { enabled: true });
              }
              await refresh();
              go('/');
            } catch (error) {
              message.textContent = error.message;
              message.className = 'message error';
            }
          },
        })));
  }

  return {
    element,
    async enter() {
      replace(body, h('p', { class: 'muted' }, 'Loading settings…'));
      try {
        showForm(await api.get('/api/settings'));
      } catch (error) {
        replace(body, h('p', { class: 'message error' }, error.message));
      }
    },
  };
}
