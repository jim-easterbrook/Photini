##  Photini - a simple photo metadata editor.
##  http://github.com/jim-easterbrook/Photini
##  Copyright (C) 2023-26  Jim Easterbrook  jim@jim-easterbrook.me.uk
##
##  This program is free software: you can redistribute it and/or
##  modify it under the terms of the GNU General Public License as
##  published by the Free Software Foundation, either version 3 of the
##  License, or (at your option) any later version.
##
##  This program is distributed in the hope that it will be useful,
##  but WITHOUT ANY WARRANTY; without even the implied warranty of
##  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the GNU
##  General Public License for more details.
##
##  You should have received a copy of the GNU General Public License
##  along with this program.  If not, see
##  <http://www.gnu.org/licenses/>.

import datetime
import itertools
import logging
import math
import os
import re

import oauthlib
import requests
from requests_oauthlib import OAuth2Session
from requests_toolbelt import MultipartEncoder, MultipartEncoderMonitor

from photini.configstore import BaseConfigStore
from photini.pyqt import *
from photini.uploader import (
    PhotiniUploader, UploadAborted, UploaderSession, UploaderUser)
from photini.widgets import DropDownSelector, Label
from photini.widgets.text import TextEdit

logger = logging.getLogger(__name__)
translate = QtCore.QCoreApplication.translate

# Mastodon API: https://docs.joinmastodon.org/methods/
# Pixelfed API: https://developers.pixelfed.org/api
# Endpoint list: https://github.com/pixelfed/pixelfed/blob/dev/routes/api.php


class PixelfedSession(UploaderSession):
    def open_connection(self):
        if self.api:
            return
        auto_refresh_kwargs = {
            'client_id': self.client_data['client_id'],
            'client_secret': self.client_data['client_secret'],
            }
        self.api = OAuth2Session(
            client_id=self.client_data['client_id'],
            token=self.user_data['token'],
            auto_refresh_url=self.client_data['api_base_url'] + '/oauth/token',
            auto_refresh_kwargs=auto_refresh_kwargs,
            token_updater=self.save_token)
        self.api.headers.update(self.headers)

    def save_token(self, token):
        self.user_data['token'] = token
        self.new_token.emit(token)

    @staticmethod
    def check_response(rsp, decode=True):
        UploaderSession.check_interrupt()
        try:
            rsp.raise_for_status()
            # some wrong api calls return the instance home page
            if rsp.headers['Content-Type'].startswith('text/html'):
                logger.error('Response is HTML')
                return None
            if decode:
                rsp = rsp.json()
        except UploadAborted:
            raise
        except Exception as ex:
            logger.error(str(ex))
            return None
        return rsp

    def api_call(self, endpoint, method='GET', **params):
        self.open_connection()
        url = self.client_data['api_base_url'] + endpoint
        rsp = self.check_response(self.api.request(method, url, **params))
        if rsp is None:
            self.close_connection()
        elif 'error' in rsp:
            logger.error('%s: %s', endpoint, rsp['error'])
            return None
        return rsp

    def paginated_api_call(self, endpoint, method='GET', **params):
        self.open_connection()
        url = self.client_data['api_base_url'] + endpoint
        rsp = self.check_response(
            self.api.request(method, url, **params), decode=False)
        while True:
            if rsp is None:
                self.close_connection()
                break
            if 'error' in rsp:
                logger.error('%s: %s', endpoint, rsp['error'])
                break
            yield rsp.json()
            if 'next' in rsp.links:
                rsp = self.check_response(
                    self.api.get(rsp.links['next']['url']), decode=False)
            else:
                break

    def upload_files(self, upload_list):
        media_ids = []
        licence = None
        default_licence = None
        upload_count = 0
        for image, convert, params in upload_list:
            upload_count += 1
            self.upload_progress.emit({
                'label': '{} ({}/{})'.format(os.path.basename(image.path),
                                             upload_count, len(upload_list)),
                'busy': True})
            if params['function']:
                # image is to be uploaded
                default_licence = params['default_license']
                licence = licence or default_licence
                # set licence
                if params['license'] != licence:
                    data = {'license': params['license']}
                    rsp = self.api_call(
                        '/api/v1/accounts/update_credentials', 'PATCH', data=data)
                    if rsp:
                        licence = params['license']
                # upload media
                fields = dict(params['media'])
                with self.open_file(image, convert) as (image_type, fileobj):
                    fields['file'] = (params['file_name'], fileobj, image_type)
                    data = MultipartEncoderMonitor(
                        MultipartEncoder(fields=fields), self.progress)
                    self.upload_progress.emit({'busy': False})
                    rsp = self.api_call('/api/v2/media', method='POST', data=data,
                                        headers={'Content-Type': data.content_type})
                self.upload_progress.emit({'busy': True})
                if rsp is None:
                    self.upload_progress.emit({
                        'error': (image, 'Image upload failed')})
                    return
                media_ids.append((image, rsp['id']))
            elif 'description' in params['media']:
                # replace alt text
                for media_id in params['media_ids']:
                    rsp = self.api_call('/api/v1/media/' + media_id,
                                        method='PUT', data=params['media'])
            for post_id in params['post_ids']:
                # update existing status
                status = params['status']
                data = {}
                for key in ('status', 'spoiler_text', 'sensitive'):
                    if key in status:
                        data[key] = status[key]
                if data:
                    rsp = self.api_call('/api/v1/statuses/' + post_id,
                                        method='PUT', data=data)
                if 'quote_approval_policy' in status:
                    rsp = self.api_call(
                        '/api/v1/statuses/' + post_id + '/interaction_policy',
                        method='PUT', data={'quote_approval_policy':
                                            status['quote_approval_policy']})
                if 'collection_ids[]' in status:
                    data = {'post_id': post_id}
                    for collection_id in status['collection_ids[]']:
                        data['collection_id'] = collection_id
                        rsp = self.api_call('/api/v1.1/collections/add',
                                            method='POST', params=data)
        # reset licence
        if licence != default_licence:
            data = {'license': default_licence}
            rsp = self.api_call(
                '/api/v1/accounts/update_credentials', 'PATCH', data=data)
        if media_ids:
            # upload status for newly uploaded images
            data = dict(params['status'])
            data['media_ids[]'] = [x[1] for x in media_ids]
            rsp = self.api_call(
                '/api/v1/statuses', method='POST', data=data)
            if rsp is None:
                self.upload_progress.emit({'error': (image, 'Post status failed')})
                return
            # store photo ids in image keywords, in main thread
            for image, media_id in media_ids:
                self.upload_progress.emit({
                    'keyword': (image, '{}:id={}'.format(
                        self.client_data['name'], media_id))})


def cfg_get(value, key, *arg):
    if arg:
        return cfg_get(value.get(key, {}), *arg)
    return value.get(key)


class PixelfedUser(UploaderUser):
    set_max_attachments = QtSignal(int)
    logger = logger
    scopes = ['read', 'write']

    def __init__(self, *arg, **kw):
        self.config_section = 'pixelfed'
        super(PixelfedUser, self).__init__(*arg, **kw)
        self.config_store = self.app.config_store
        instance = self.config_store.get('pixelfed', 'instance')
        if instance:
            # update stored token, if any
            token = self.get_password()
            if token:
                self.set_password(None)
            self.config_section = 'pixelfed ' + instance
            if token:
                self.set_password(token)
        # add drop down to add or select a server
        self.server_list = QtWidgets.QComboBox()
        # add known instances
        self.local_config = BaseConfigStore('pixelfed')
        for section in self.local_config.config.sections():
            self.server_list.addItem(section)
            if section == instance:
                self.server_list.setCurrentIndex(self.server_list.count() - 1)
        # last row is for a server to be added
        self.new_instance = translate('Widgets', '<new>')
        self.server_list.addItem(self.new_instance)
        self.server_list.setInsertPolicy(
            self.server_list.InsertPolicy.InsertAtCurrent)
        self.select_server(self.server_list.currentIndex(), log_in=False)
        self.server_list.activated.connect(self.select_server)
        self.addWidget(self.server_list, 1, 0)

    @QtSlot(int)
    @catch_all()
    def select_server(self, idx, log_in=True):
        self.user_data = {}
        self.connection_changed.emit(False)
        instance = self.server_list.itemText(idx)
        if instance == self.new_instance:
            self.connect_button.setEnabled(False)
            self.server_list.insertItem(0, '')
            self.server_list.setCurrentIndex(0)
            self.server_list.setEditable(True)
            self.server_list.lineEdit().setPlaceholderText('<instance>')
            self.server_list.lineEdit().editingFinished.connect(self.new_server)
            return
        self.server_list.setEditable(False)
        self.connect_button.setEnabled(True)
        self.config_section = 'pixelfed ' + instance
        self.config_store.set('pixelfed', 'instance', instance)
        if log_in:
            self.log_in(do_auth=False)

    @QtSlot()
    @catch_all()
    def new_server(self):
        if self.server_list.currentText():
            self.select_server(0, log_in=True)
        else:
            self.server_list.removeItem(0)

    def on_connect(self, widgets):
        with self.session(parent=self) as session:
            yield 'connected', session.api.authorized
            # get user info
            account = session.api_call('/api/v1/accounts/verify_credentials')
            if not account:
                self.log_out()
                yield 'connected', False
            self.user_data['id'] = account['id']
            self.user_data['lang'] = account['source']['language']
            # get icon
            icon_url = account['avatar_static']
            rsp = session.check_response(
                session.api.get(icon_url), decode=False)
            yield 'user', (account['display_name'], rsp and rsp.content)
            # get instance info
            instance_config = session.api_call('/api/v2/instance')
            if not instance_config:
                yield 'connected', False
            version = instance_config['version']
            logger.info('server version "%s"', version)
            match = re.match(r'(\d+)\.(\d+)\.(\d+)', version)
            if match:
                mastodon_version = tuple(int(x) for x in match.groups())
            else:
                logger.error('Unrecognised version "%s"', version)
                yield 'connected', False
            if mastodon_version < (3, 1, 3):
                logger.error('Server version "%s" is not supported', version)
                yield 'connected', False
            mastodon_api = cfg_get(
                instance_config, 'api_versions', 'mastodon') or 0
            match = re.search(r'Pixelfed\s+(\d+)\.(\d+)\.(\d+)', version)
            if match:
                pixelfed_version = tuple(int(x) for x in match.groups())
            else:
                pixelfed_version = (0, 0, 0)
            if pixelfed_version >= (0, 14, 4):
                pixelfed_config = session.api_call('/api/v2.1/config') or {}
            else:
                pixelfed_config = {}
            collections_api = cfg_get(
                pixelfed_config, 'features', 'collections','api_version')
            mastodon_config = instance_config['configuration']
            self.set_max_attachments.emit(
                mastodon_config['statuses']['max_media_attachments'])
            widgets['status'].set_length(
                mastodon_config['statuses']['max_characters'])
            self.unavailable['albums'] = pixelfed_version < (0, 11, 4)
            self.unavailable['comments_disabled'] = self.unavailable['albums']
            self.unavailable['license'] = pixelfed_version < (0, 11, 1)
            # don't know when quote_approval_policy was added to Pixelfed
            self.unavailable['quote_approval_policy'] = not (
                mastodon_api >= 7 or pixelfed_version >= (0, 0, 1))
            self.unavailable['new_album'] = collections_api != '1.2'
            # alt text can be updated if pixelfed_version >= 0.10.6
            self.unavailable['description'] = pixelfed_version < (0, 10, 6)
            self.unavailable['sync_remote'] = pixelfed_version < (0, 10, 6)
            media = mastodon_config['media_attachments']
            self.supported_mime_types = media['supported_mime_types']
            self.max_size = {
                'image': {'bytes': media['image_size_limit'],
                          'pixels': media['image_matrix_limit']},
                'video': {'bytes': media['video_size_limit'],
                          'pixels': media['video_matrix_limit']},
                }
            yield None, None
            # get user preferences
            prefs = session.api_call('/api/v1/preferences')
            if prefs is None:
                yield 'connected', False
            if prefs['posting:default:language']:
                self.user_data['lang'] = prefs['posting:default:language']
            widgets['sensitive'].setChecked(
                prefs['posting:default:sensitive'])
            widgets['visibility'].set_value(
                prefs['posting:default:visibility'])
            widgets['quote_approval_policy'].set_value(
                prefs.get('posting:default:quote_policy', 'public'))
            if pixelfed_version >= (0, 11, 9):
                self.compose_settings = session.api_call(
                    '/api/v1.1/compose/settings')
                if 'default_license' in self.compose_settings:
                    widgets['license'].set_value(
                        int(self.compose_settings['default_license']))
                if 'default_scope' in self.compose_settings:
                    widgets['visibility'].set_value(
                        self.compose_settings['default_scope'])
            else:
                self.compose_settings = {
                    'max_altext_length': 5000,
                    'default_license': widgets['license'].get_value(),
                    'media_descriptions': True,
                    }
            yield None, None
            # get collections
            if self.unavailable['albums']:
                return
            if collections_api == '1.2':
                endpoint = '/api/v1.2/collections/self'
                params = {}
                while True:
                    rsp = session.api_call(endpoint, params=params)
                    collections = rsp['data']
                    for collection in collections:
                        collection['writeable'] = collection[
                            'post_count'] < collection['max_posts']
                        yield 'album', collection
                    params['cursor'] = rsp['meta']['next_cursor']
                    if not params['cursor']:
                        break
            else:
                # default max collection length is 100
                max_collection_length = cfg_get(
                    pixelfed_config, 'limits', 'collections',
                    'max_collection_length') or 100
                endpoint = '/api/v1.1/collections/accounts/{}'.format(
                    self.user_data['id'])
                params = {'page': 1}
                while True:
                    collections = session.api_call(endpoint, params=params)
                    if not collections:
                        break
                    for collection in collections:
                        collection['writeable'] = collection[
                            'post_count'] < max_collection_length
                        yield 'album', collection
                    params['page'] += 1

    def load_user_data(self):
        instance = self.server_list.currentText()
        if not instance:
            return False
        data = {'name': instance,
                'api_base_url': 'https://' + instance}
        if instance in self.local_config.config:
            for option in self.local_config.config.options(instance):
                data[option] = self.local_config.get(instance, option)
        if 'client_id' not in data:
            data = self.register_app(instance)
        if not data:
            self.server_list.removeItem(self.server_list.currentIndex())
            return False
        self.client_data = data
        # get user access token
        token = self.get_password()
        if not token:
            return False
        self.user_data['token'] = eval(token)
        return True

    def service_name(self):
        if 'token' in self.user_data:
            # logged in to a particular server
            return self.client_data['name']
        return translate('PixelfedTab', 'Pixelfed')

    def new_session(self, **kw):
        session = PixelfedSession(
            user_data=self.user_data, client_data=self.client_data, **kw)
        session.new_token.connect(self.new_token)
        return session

    def register_app(self, instance):
        # create new registration
        api_base_url = 'https://' + instance
        data = {
            'client_name': 'Photini',
            'scopes': ' '.join(self.scopes),
            'redirect_uris': 'http://127.0.0.1',
            'website': 'https://photini.readthedocs.io/',
            }
        rsp = PixelfedSession.check_response(requests.post(
            api_base_url + '/api/v1/apps', data=data, timeout=20))
        if not rsp:
            return None
        client_id = rsp['client_id']
        client_secret = rsp['client_secret']
        # store result
        self.local_config.set(instance, 'client_id', client_id)
        self.local_config.set(instance, 'client_secret', client_secret)
        self.local_config.save()
        return {
            'name': instance,
            'api_base_url': api_base_url,
            'client_id': client_id,
            'client_secret': client_secret,
            }

    def auth_exchange(self, redirect_uri):
        with OAuth2Session(self.client_data['client_id'],
                           redirect_uri=redirect_uri,
                           scope=self.scopes) as session:
            authorization_url, state = session.authorization_url(
                self.client_data['api_base_url'] + '/oauth/authorize')
            result = yield authorization_url
            # often get more scopes than asked for, which upsets
            # requests_oauthlib
            os.environ['OAUTHLIB_RELAX_TOKEN_SCOPE'] = '1'
            try:
                token = session.fetch_token(
                    self.client_data['api_base_url'] + '/oauth/token',
                    client_secret=self.client_data['client_secret'],
                    code=result['code'][0])
            except Exception as ex:
                instance = self.client_data['name']
                logger.error('%s: %s', instance, str(ex))
                if isinstance(ex, oauthlib.oauth2.InvalidClientError):
                    self.config_store.delete('pixelfed', 'instance')
                    if instance in self.local_config.config:
                        del self.local_config.config[instance]
                        self.local_config.save()
                return
        if 'access_token' not in token:
            logger.info('No access token received')
            return
        self.new_token(token)
        self.connection_changed.emit(True)

    @QtSlot(dict)
    @catch_all()
    def new_token(self, token):
        self.user_data['token'] = token
        self.set_password(repr(token))


class ThumbList(QtWidgets.QWidget):
    def __init__(self, *arg, scroll_area=None, **kw):
        super(ThumbList, self).__init__(*arg, **kw)
        self.scroll_area = scroll_area
        self.app = QtWidgets.QApplication.instance()
        self.setLayout(QtWidgets.QVBoxLayout())
        self.layout().addStretch(1)
        self.image_selection = []
        self.max_media_attachments = 4

    @QtSlot(int)
    @catch_all()
    def set_max_attachments(self, max_media_attachments):
        self.max_media_attachments = max_media_attachments
        self.new_selection(self.app.image_list.get_selected_images())

    def get_selected_images(self):
        return [x[0] for x in self.image_selection]

    def new_selection(self, selection):
        width = self.layout().contentsRect().width()
        n = len(self.image_selection)
        while n:
            n -= 1
            if self.image_selection[n][0] not in selection:
                image, widget = self.image_selection.pop(n)
                self.layout().removeWidget(widget)
                widget.setParent(None)
        selection = selection[:self.max_media_attachments]
        added = False
        for image in selection:
            if image not in self.get_selected_images():
                widget = QtWidgets.QLabel()
                widget.setWordWrap(True)
                widget.setFrameStyle(widget.Shape.Box)
                widget.setStyleSheet('QLabel {background-color: black;}')
                widget.setToolTip(image.name)
                widget.setAlignment(Qt.AlignmentFlag.AlignHCenter |
                                    Qt.AlignmentFlag.AlignVCenter)
                widget.setFixedSize(width, width)
                image.load_thumbnail(label=widget)
                self.layout().insertWidget(self.layout().count() - 1, widget)
                self.image_selection.append((image, widget))
                added = True
        if added and self.scroll_area:
            QtCore.QTimer.singleShot(1, self.scroll_to_last_widget)

    @QtSlot()
    @catch_all()
    def scroll_to_last_widget(self):
        scroll_bar = self.scroll_area.verticalScrollBar()
        scroll_bar.setValue(scroll_bar.maximum())


class ScrollArea(QtWidgets.QScrollArea):
    @catch_all()
    def resizeEvent(self, event):
        super(ScrollArea, self).resizeEvent(event)
        self.widget().setFixedWidth(self.viewport().contentsRect().width())


class TabWidget(PhotiniUploader):
    logger = logger

    def __init__(self, *arg, **kw):
        self.user_widget = PixelfedUser()
        super(TabWidget, self).__init__(*arg, **kw)

    @staticmethod
    def tab_name():
        return translate('PixelfedTab', 'Pixelfed upload',
                         'Full name of tab shown as a tooltip')

    @staticmethod
    def tab_short_name():
        return translate('PixelfedTab', '&Pixelfed',
                         'Shortest possible name used as tab label')

    def config_columns(self):
        self.replace_prefs = {'description': True}
        self.upload_prefs = {}
        ## first column
        column = QtWidgets.QGridLayout()
        column.setContentsMargins(0, 0, 0, 0)
        scroll_area = ScrollArea()
        scroll_area.setMinimumWidth(width_for_text(scroll_area, 'x' * 14))
        self.widget['thumb_list'] = ThumbList(scroll_area=scroll_area)
        self.user_widget.set_max_attachments.connect(
            self.widget['thumb_list'].set_max_attachments)
        scroll_area.setWidget(self.widget['thumb_list'])
        scroll_area.setWidgetResizable(True)
        scroll_area.setVerticalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAlwaysOn)
        column.addWidget(scroll_area, 0, 0)
        yield column, 0
        ## second column
        column = QtWidgets.QGridLayout()
        column.setContentsMargins(0, 0, 0, 0)
        group = QtWidgets.QGroupBox()
        group.setLayout(FormLayout(wrapped=True))
        sub_grid = QtWidgets.QGridLayout()
        sub_grid.setContentsMargins(0, 0, 0, 0)
        sub_grid.addWidget(
            Label(translate('PixelfedTab', 'Caption'), layout=group.layout()),
            0, 0)
        self.widget['auto_status'] = QtWidgets.QPushButton(
            translate('PixelfedTab', 'Generate'))
        self.widget['auto_status'].clicked.connect(self.auto_status)
        sub_grid.addWidget(self.widget['auto_status'], 0, 2)
        self.widget['status'] = TextEdit(
            'status', spell_check=True, length_check={
                'length': 1000, 'length_always': True, 'length_bytes': False})
        policy = self.widget['status'].sizePolicy()
        policy.setVerticalStretch(1)
        self.widget['status'].setSizePolicy(policy)
        sub_grid.addWidget(self.widget['status'], 1, 0, 1, 3)
        sub_grid.setColumnStretch(1, 1)
        group.layout().addRow(sub_grid)
        self.widget['spoiler_text'] = TextEdit(
            'spoiler_text', height=1, spell_check=True, length_check={
                'length': 140, 'length_always': True, 'length_bytes': False})
        self.widget['spoiler_text'].textChanged.connect(self.new_spoiler_text)
        group.layout().addRow(
            translate('PixelfedTab', 'Spoiler'), self.widget['spoiler_text'])
        column.addWidget(group, 0, 0)
        yield column, 1
        ## third column
        column = QtWidgets.QGridLayout()
        column.setContentsMargins(0, 0, 0, 0)
        group = QtWidgets.QGroupBox()
        group.setMinimumWidth(width_for_text(group, 'x' * 23))
        group.setLayout(FormLayout(wrapped=True))
        # visibility
        self.widget['visibility'] = DropDownSelector(
            'visibility', values = (
                (translate('PixelfedTab', 'Public'), 'public'),
                (translate('PixelfedTab', 'Unlisted'), 'unlisted'),
                (translate('PixelfedTab', 'Followers only'), 'private')),
            default='public', with_multiple=False)
        group.layout().addRow(translate('PixelfedTab', 'Post visibility'),
                              self.widget['visibility'])
        # sensitive
        self.widget['sensitive'] = QtWidgets.QCheckBox(
            translate('PixelfedTab', 'Sensitive post'))
        group.layout().addRow(self.widget['sensitive'])
        # comments disabled
        self.widget['comments_disabled'] = QtWidgets.QCheckBox(
            translate('PixelfedTab', 'Disable comments'))
        group.layout().addRow(self.widget['comments_disabled'])
        # licence
        self.widget['license'] = DropDownSelector(
            'license', values=(
                (translate('PixelfedTab', 'All Rights Reserved'), 1),
                (translate('PixelfedTab', 'Public Domain Work'), 5),
                (translate('PixelfedTab',
                           'Public Domain Dedication (CC0)'), 6),
                (translate('PixelfedTab', 'Attribution'), 11),
                (translate('PixelfedTab', 'Attribution-ShareAlike'), 12),
                (translate('PixelfedTab', 'Attribution-NonCommercial'), 13),
                (translate('PixelfedTab',
                           'Attribution-NonCommercial-ShareAlike'), 14),
                (translate('PixelfedTab', 'Attribution-NoDerivs'), 15),
                (translate('PixelfedTab',
                           'Attribution-NonCommercial-NoDerivs'), 16),
                ),
            default=1, with_multiple=False)
        group.layout().addRow(
            translate('PixelfedTab', 'Licence'), self.widget['license'])
        # quote_approval_policy
        self.widget['quote_approval_policy'] = DropDownSelector(
            'quote_approval_policy', values=(
                (translate('PixelfedTab', 'Anyone'), 'public'),
                (translate('PixelfedTab', 'Followers'), 'followers'),
                (translate('PixelfedTab', 'Just me'), 'nobody')),
            default='public', with_multiple=False)
        group.layout().addRow(translate('PixelfedTab', 'Who can quote'),
                              self.widget['quote_approval_policy'])
        column.addWidget(group, 0, 0)
        # update alt text
        self.widget['sync_remote'] = QtWidgets.QPushButton(
            translate('PixelfedTab', 'Update remote'))
        self.widget['sync_remote'].clicked.connect(self.sync_remote)
        column.addWidget(self.widget['sync_remote'], 2, 0)
        yield column, 0
        ## last column
        # list of albums
        column = self.album_list(
            label=translate('PixelfedTab', 'Add to collections'),
            max_selected=3)
        # create new collection
        self.widget['new_album'] = QtWidgets.QPushButton(
            translate('PixelfedTab', 'New collection'))
        self.widget['new_album'].clicked.connect(self.new_album)
        column.addWidget(self.widget['new_album'], 1, 0)
        yield column, 0

    @QtSlot()
    @catch_all()
    def new_spoiler_text(self):
        if self.widget['spoiler_text'].get_value():
            self.widget['sensitive'].setChecked(True)
            self.widget['sensitive'].setEnabled(False)
        else:
            self.widget['sensitive'].setEnabled(True)

    def accepted_image_type(self, file_type):
        return file_type in self.user_widget.supported_mime_types

    def process_image(self, image):
        image = self.read_image(image)
        image = self.data_to_image(image)
        # reduce image size
        w, h = image['width'], image['height']
        shrink = math.sqrt(float(w * h) /
                           float(self.user_widget.max_size['image']['pixels']))
        if shrink > 1.0:
            w = int(float(w) / shrink)
            h = int(float(h) / shrink)
            logger.info('Resizing %s to %dx%d pixels', image['name'], w, h)
            image = self.resize_image(image, w, h)
        # convert to jpeg and reduce size if necessary
        image = self.image_to_data(
            image, mime_type='image/jpeg',
            max_size=self.user_widget.max_size['image']['bytes'])
        return image['data'], image['mime_type']

    def get_selected_images(self):
        return self.widget['thumb_list'].get_selected_images()

    @QtSlot()
    @catch_all()
    def sync_remote(self):
        image_list = {}
        for image in self.app.image_list.get_selected_images():
            for keyword, groups in image.metadata.keywords.match_tags(
                    r'^' + self.user_widget.client_data['name'] +
                    r':id=(.+)$'):
                image_list[groups[0]] = image
        if not image_list:
            return
        with Busy():
            with self.user_widget.session(parent=self) as session:
                for media_id, image in image_list.items():
                    data = {'description': self.alt_text(image)}
                    session.api_call(
                        '/api/v1/media/{}'.format(media_id), 'PUT', data=data)

    def alt_text(self, image):
        description = []
        lang = self.user_widget.user_data['lang']
        max_len = int(self.user_widget.compose_settings['max_altext_length'])
        if image.metadata.alt_text:
            text = image.metadata.alt_text.best_match(lang)
            description.append(text)
            max_len -= len(text) + 2
        if image.metadata.alt_text_ext:
            text = image.metadata.alt_text_ext.best_match(lang)
            if len(text) <= max_len:
                description.append(text)
        if description:
            return '\n\n'.join(description)
        return ''

    def focus(self, image):
        md = image.metadata
        if not md.image_region:
            return None
        portrait_format = md.dimensions.portrait_format()
        transform = md.orientation.get_transform()
        if transform and transform.isRotating():
            portrait_format = not portrait_format
        if portrait_format:
            roles = ('landscapeCropping', 'squareCropping', 'recomCropping',
                     'cropping', 'portraitCropping')
        else:
            roles = ('squareCropping', 'portraitCropping', 'landscapeCropping',
                     'recomCropping', 'cropping')
        for role in roles:
            for region in md.image_region:
                if not region.has_role(role):
                    continue
                points = region.to_Qt(image)
                boundary = region['Iptc4xmpExt:RegionBoundary']
                if boundary['Iptc4xmpExt:rbShape'] == 'rectangle':
                    centre = (points.at(0) + points.at(1)) / 2.0
                elif boundary['Iptc4xmpExt:rbShape'] == 'circle':
                    centre = points.at(0)
                else:
                    centre = points.boundingRect().center()
                if transform:
                    centre = transform.map(centre)
                return (centre.x() * 2.0) - 1.0, 1.0 - (centre.y() * 2.0)
        return None

    def get_upload_params(self, image, state):
        # get user preferences for this upload
        upload_prefs, replace_prefs, photo_id = self.replace_dialog(image)
        if not upload_prefs:
            # user cancelled dialog or chose to do nothing
            return None
        if 'ask_alt_text' not in state:
            state['ask_alt_text'] = self.user_widget.compose_settings[
                                                        'media_descriptions']
        params = {'file_name': os.path.basename(image.path),
                  'media': {}, 'status': {}, 'media_ids': [], 'post_ids': []}
        # set upload function (only for compatibility with other uploaders)
        if upload_prefs['new_photo']:
            params['function'] = 'XXX'
        else:
            params['function'] = None
            for keyword, groups in image.metadata.keywords.match_tags(
                    r'^' + self.user_widget.client_data['name'] +
                    r':id=(.+)$'):
                params['media_ids'].append(groups[0])
        post_ids_needed = False
        # 'description' is the ALT text for an image
        if upload_prefs['new_photo'] or replace_prefs['description']:
            params['media']['description'] = self.alt_text(image)
            if state['ask_alt_text'] and not params['media']['description']:
                dialog = QtWidgets.QMessageBox(parent=self)
                dialog.setWindowTitle(
                    translate('PixelfedTab', 'Photini: alt text'))
                dialog.setText('<h3>{}</h3>'.format(
                    translate('PixelfedTab', 'Missing alt text.')))
                dialog.setInformativeText(translate(
                    'PixelfedTab', 'File "{file_name}" does not have any'
                    ' "alt text" for accessibility.'
                    ' Would you like to upload it anyway?').format(
                        file_name=os.path.basename(image.path)))
                dialog.setStandardButtons(dialog.StandardButton.Yes |
                                          dialog.StandardButton.YesToAll |
                                          dialog.StandardButton.Abort)
                dialog.setIcon(dialog.Icon.Warning)
                result = execute(dialog)
                if result == dialog.StandardButton.YesToAll:
                    state['ask_alt_text'] = False
                elif result == dialog.StandardButton.Abort:
                    return 'abort'
        if upload_prefs['new_photo']:
            focus = self.focus(image)
            if focus:
                params['media']['focus'] = '{:f},{:f}'.format(*focus)
            params['license'] = self.widget['license'].get_value()
            params['default_license'] = int(
                self.user_widget.compose_settings['default_license'])
            params['status']['visibility'] = self.widget[
                'visibility'].get_value()
            if not self.user_widget.unavailable['comments_disabled']:
                params['status']['comments_disabled'] = ('0', '1')[
                    self.widget['comments_disabled'].isChecked()]
        # 'status' is the text caption that accompanies the media
        if upload_prefs['new_photo'] or replace_prefs['status']:
            params['status']['status'] = self.widget[
                'status'].get_value() or params['file_name']
            post_ids_needed = True
        if upload_prefs['new_photo'] or replace_prefs['spoiler_text']:
            params['status']['spoiler_text'] = self.widget[
                'spoiler_text'].get_value()
            post_ids_needed = True
        if upload_prefs['new_photo'] or replace_prefs['sensitive']:
            params['status']['sensitive'] = ('0', '1')[
                self.widget['sensitive'].isChecked()]
            post_ids_needed = True
        if upload_prefs['new_photo'] or replace_prefs['quote_approval_policy']:
            if not self.user_widget.unavailable['quote_approval_policy']:
                params['status']['quote_approval_policy'] = self.widget[
                    'quote_approval_policy'].get_value()
                post_ids_needed = True
        if upload_prefs['new_photo'] or replace_prefs['albums']:
            if not self.user_widget.unavailable['albums']:
                # collections to add post to
                album_ids = self.widget['albums'].get_checked_ids()
                if album_ids:
                    params['status']['collection_ids[]'] = album_ids
                post_ids_needed = True
        if post_ids_needed and not upload_prefs['new_photo']:
            # find post(s) containing this image
            seeking = list(params['media_ids'])
            with Busy():
                with self.user_widget.session(parent=self) as session:
                    for rsp in session.paginated_api_call(
                            '/api/v1/accounts/{}/statuses'.format(
                                self.user_widget.user_data['id']),
                            params={'only_media': True}):
                        for post in rsp:
                            for media in post['media_attachments']:
                                if media['id'] in seeking:
                                    params['post_ids'].append(post['id'])
                                    seeking.remove(media['id'])
                        if not seeking:
                            break
        return params

    def replace_dialog(self, image):
        return super(TabWidget, self).replace_dialog(
            image, (('status',
                     translate('PixelfedTab', 'Replace post caption')),
                    ('spoiler_text',
                     translate('PixelfedTab', 'Replace spoiler text')),
                    ('sensitive',
                     translate('PixelfedTab', 'Change sensitive setting')),
                    ('quote_approval_policy',
                     translate('PixelfedTab', 'Change who can quote')),
                    ('description',
                     translate('PixelfedTab', 'Replace alt text')),
                    ('albums',
                     translate('PixelfedTab', 'Add to selected collections')),),
            replace=False)

    def enable_upload_button(self, selection=None):
        selection = selection or self.app.image_list.get_selected_images()
        super(TabWidget, self).enable_upload_button(selection=selection)
        if (self.buttons['upload'].isEnabled()
                and len(selection) > self.widget[
                    'thumb_list'].max_media_attachments
                and not self.buttons['upload'].is_checked()):
            self.buttons['upload'].setEnabled(False)
        self.widget['thumb_list'].new_selection(selection)
        enabled = self.widget['status'].isEnabled()
        self.widget['sync_remote'].setEnabled(enabled and bool(selection))
        self.widget['auto_status'].setEnabled(
            enabled and (len(selection) > 0 and len(selection) <=
                         self.widget['thumb_list'].max_media_attachments))

    @QtSlot()
    @catch_all()
    def auto_status(self):
        result = {
            'title': [], 'headline': [], 'description': [], 'keywords': [],
            'date_taken': []}
        for image in self.get_selected_images():
            for key in result:
                result[key].append(getattr(image.metadata, key))
        lang = self.user_widget.user_data['lang']
        result['title'] = [x.best_match(lang) for x in result['title'] if x]
        result['headline'] = [str(x) for x in result['headline'] if x]
        result['description'] = [
            x.best_match(lang) for x in result['description'] if x]
        result['keywords'] = [x.human_tags() for x in result['keywords'] if x]
        result['keywords'] = list(itertools.chain(*result['keywords']))
        result['date_taken'] = [
            x.to_ISO_8601(precision=3) for x in result['date_taken'] if x]
        strings = []
        for key in ('title', 'headline', 'description'):
            if not result[key]:
                continue
            string = result[key][0]
            for text in result[key][1:]:
                if string in text:
                    string = text
                elif text not in string:
                    string += '\n' + text
            strings.append(string)
        if result['keywords']:
            # remove punctuation
            keywords = [re.sub(r'[^\w\s]', '', x, flags=re.UNICODE)
                        for x in result['keywords']]
            # convert to #CamelCase
            keywords = ['#' + ''.join([(y, y.capitalize())[y[0].islower()]
                                       for y in x.split()]) for x in keywords]
            strings.append(' '.join(set(keywords)))
        if strings and result['date_taken']:
            start = min(result['date_taken'])
            stop = max(result['date_taken'])
            if stop != start:
                strings[0] = '{}..{}: {}'.format(start, stop, strings[0])
            elif start != datetime.date.today().isoformat():
                strings[0] = '{}: {}'.format(start, strings[0])
        self.widget['status'].set_value('\n\n'.join(strings))

    @QtSlot()
    @catch_all()
    def new_album(self):
        dialog = QtWidgets.QDialog(parent=self)
        dialog.setWindowTitle(translate('PixelfedTab', 'Create new collection'))
        dialog.setLayout(FormLayout())
        title = TextEdit('title', height=1, spell_check=True, length_check={
            'length': 50, 'length_always': True, 'length_bytes': False})
        dialog.layout().addRow(translate('PixelfedTab', 'Title'), title)
        description = TextEdit('description', spell_check=True, length_check={
            'length': 500, 'length_always': True, 'length_bytes': False})
        dialog.layout().addRow(
            translate('PixelfedTab', 'Description'), description)
        visibility = DropDownSelector(
            'visibility', values = (
                (translate('PixelfedTab', 'Public'), 'public'),
                (translate('PixelfedTab', 'Followers only'), 'private'),
                (translate('PixelfedTab', 'Draft'), 'draft')),
            default='public', with_multiple=False)
        dialog.layout().addRow(
            translate('PixelfedTab', 'Collection visibility'), visibility)
        sort = DropDownSelector(
            'sort', values = (
                (translate('PixelfedTab', 'Oldest first'), 'oldest'),
                (translate('PixelfedTab', 'Newest first'), 'recent')),
            default='oldest', with_multiple=False)
        dialog.layout().addRow(
            translate('PixelfedTab', 'Post sorting'), sort)
        sensitive = QtWidgets.QCheckBox(
            translate('PixelfedTab', 'Sensitive/NSFW content'))
        dialog.layout().addRow('', sensitive)
        button_box = QtWidgets.QDialogButtonBox(
            QtWidgets.QDialogButtonBox.StandardButton.Ok |
            QtWidgets.QDialogButtonBox.StandardButton.Cancel)
        button_box.accepted.connect(dialog.accept)
        button_box.rejected.connect(dialog.reject)
        dialog.layout().addRow(button_box)
        if execute(dialog) != QtWidgets.QDialog.DialogCode.Accepted:
            return
        data = {
            'title': title.toPlainText(),
            'description': description.toPlainText(),
            'visibility': visibility.get_value(),
            'sort': sort.get_value(),
            'sensitive': sensitive.isChecked(),
            }
        if not data['title']:
            return
        with self.user_widget.session(parent=self) as session:
            collection = session.api_call(
                '/api/v1.2/collections/', method='POST', data=data)
        if collection:
            collection['writeable'] = True
            widget = self.widget['albums'].add_album(collection, index=0)
            widget.setChecked(True)
