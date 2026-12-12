"""从已验签内部包生成适合新用户的独立下载包，不改写 App 和 LATEST。"""
import base64
from html import escape
from pathlib import Path
import re
import shutil
import subprocess
from tempfile import TemporaryDirectory
from zipfile import ZipFile

from build_app import APP_BUNDLE, APP_NAME, bundle_hash
from package_app import RELEASE, SOURCE, sha256, staged_release, verify_app

DOCS = SOURCE / 'docs'
NOTICES = ('LICENSE', 'THIRD_PARTY_NOTICES.txt', 'THIRD_PARTY_RUNTIME.txt')


def inline(text):
    text = escape(text)
    text = re.sub(r'\*\*(.+?)\*\*', r'<strong>\1</strong>', text)
    text = re.sub(r'`([^`]+)`', r'<code>\1</code>', text)
    return re.sub(r'\[([^\]]+)\]\((https://[^)]+)\)', r'<a href="\2" rel="noreferrer">\1</a>', text)


def guides(icon):
    """HTML 与纯文本共用同一份项目指南，图片内嵌供离线阅读。"""
    raw = (DOCS / 'GETTING_STARTED.md').read_text()
    prompt = (DOCS / 'AI_SETUP.txt').read_text().strip()
    version = (SOURCE / 'VERSION').read_text().strip()
    if f'{APP_NAME}-{version}-macOS-arm64.zip' not in raw or version not in prompt:
        raise ValueError('请核对新手指南与提示词的版本号')
    if not prompt or raw.count(prompt) != 1:
        raise ValueError('请同步更新图文说明里的 提示词')
    html, plain = [], []
    mode, ticks = None, 0
    for block in raw.strip().split('\n\n'):
        block = block.strip()
        if block.startswith('<details>'):
            mode = 'prompt'
            continue
        if block == '</details>':
            mode = None
            continue
        if mode == 'prompt' or '](AI_SETUP.txt)' in block:
            continue
        if block.startswith('!['):
            alt, filename = re.fullmatch(r'!\[(.+?)\]\((images/[a-z0-9-]+\.png)\)', block).groups()
            encoded = base64.b64encode((DOCS / filename).read_bytes()).decode()
            html.append(f'<figure><img src="data:image/png;base64,{encoded}" alt="{escape(alt)}"><figcaption>{escape(alt)}</figcaption></figure>')
            continue
        if block.startswith('#'):
            level, title = block.split(' ', 1)
            depth = len(level)
            name = ''
            if depth == 2:
                ticks += 1
                name = f' id="part{ticks}"'
            html.append(f'<h{depth}{name}>{escape(title)}</h{depth}>')
            plain.append(title)
            continue
        plain.append(re.sub(r'\[(.+?)\]\((https://[^)]+)\)', r'\1（\2）', block.replace('**','').replace('```text\n','').replace('`','')).strip())
        if block.startswith('打开你平时用的 AI'):
            html.append('<p>' + inline(block) + '</p>')
            html.append('<div class="box"><button data-target="prompt">复制提示词</button>'
                        '<details><summary>查看完整提示词</summary><pre id="prompt">' + escape(prompt) + '</pre></details></div>')
            plain.append('请打开同目录的「02-提示词.txt」复制完整内容。')
        elif block.startswith('```text'):
            message = block.splitlines()[1]
            html.append('<div class="box"><pre id="sample">' + escape(message) +
                        '</pre><button data-target="sample">复制测试消息</button></div>')
        elif re.match(r'^(?:\d+\. |\- )', block):
            tag = 'ul' if block.startswith('-') else 'ol'
            html.append('<'+tag+'>'+''.join('<li>'+inline(re.sub(r'^(?:\d+\. |\- )','',item))+'</li>' for item in block.splitlines())+'</'+tag+'>')
        else:
            html.append('<p>'+inline(block)+'</p>')
    page = (DOCS / 'welcome.template.html').read_text()
    page = page.replace('@@ICON@@',base64.b64encode(icon).decode()).replace('@@VERSION@@',(SOURCE / 'VERSION').read_text().strip())
    return page.replace('@@CONTENT@@','\n'.join(html)), '\n\n'.join(plain)+'\n'


def make_share():
    version = (SOURCE / 'VERSION').read_text().strip()
    with staged_release(RELEASE) as app, TemporaryDirectory(suffix='.nosync') as tmp:
        if app is None:
            raise ValueError('请先用 package_app.py 生成当前版本的内部包')
        verify_app(app,version)
        arch = subprocess.check_output(['/usr/bin/lipo','-archs',str(app/'Contents/MacOS'/APP_NAME)],text=True).strip()
        if arch != 'arm64' or not (SOURCE / 'THIRD_PARTY_RUNTIME.txt').read_text().startswith(
                f'{APP_NAME} {version} third-party runtime notices\n'):
            raise ValueError('请先为当前架构和版本复核依赖声明及首次设置指引')
        title = f'{APP_NAME}-{version}-macOS-{arch}'
        folder = Path(tmp) / title
        folder.mkdir()
        target = folder / APP_BUNDLE
        subprocess.run(['/usr/bin/ditto','--norsrc','--noextattr',str(app),str(target)],check=True)
        page, plain = guides((app / 'Contents/Resources/runtime/ui/app-icon.png').read_bytes())
        (folder/'01-先读我.html').write_text(page)
        shutil.copyfile(DOCS/'AI_SETUP.txt',folder/'02-提示词.txt')
        (folder/'03-手动设置.txt').write_text(plain)
        for item in ('README.md', *NOTICES):
            if (SOURCE/item).read_bytes() != (app/'Contents/Resources/runtime'/item).read_bytes():
                raise ValueError(f'包内说明与当前文件不一致，请重新构建 {item}')
            if item in NOTICES:
                shutil.copyfile(SOURCE/item,folder/item)
        zip_path = folder.parent / (title + '.zip')
        subprocess.run(['/usr/bin/ditto','-c','-k','--norsrc','--noextattr','--keepParent',str(folder),str(zip_path)],check=True)
        with ZipFile(zip_path) as raw:
            if raw.testzip() or any(not name.startswith(title+'/') or '..' in Path(name).parts for name in raw.namelist()):
                raise ValueError('下载包结构异常')
        unzipped = Path(tmp) / 'verify'
        subprocess.run(['/usr/bin/ditto','-x','-k',str(zip_path),str(unzipped)],check=True)
        check = unzipped / title
        verify_app(check/APP_BUNDLE,version)
        if bundle_hash(check) != bundle_hash(folder) or bundle_hash(check/APP_BUNDLE) != bundle_hash(app):
            raise ValueError('解压后的内容与待发布文件不同')
        output = RELEASE / zip_path.name
        shutil.copyfile(zip_path,output)
        digest = sha256(output)
        output.with_suffix('.zip.sha256').write_text(f'{digest}  {output.name}\n')
        print(output.name, digest)


if __name__ == '__main__':
    make_share()
