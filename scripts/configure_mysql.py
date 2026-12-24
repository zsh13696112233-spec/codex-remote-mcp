"""在本机终端准备当前工程的 MySQL 凭据。"""
import argparse
import getpass
import os
from pathlib import Path
import tempfile


def escape(value):
    # Java Properties 的 Unicode 转义以 UTF-16 编码单元为单位。
    units = value.encode('utf-16-be')
    return ''.join(f'\\u{int.from_bytes(units[i:i + 2], "big"):04x}' for i in range(0, len(units), 2))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--ensure', action='store_true', help='已有本机文件或环境凭据时直接返回')
    args = parser.parse_args()
    path = Path(__file__).resolve().parents[1] / 'config/local/mysql.properties'
    if args.ensure:
        has_user = os.environ.get('SPRING_DATASOURCE_USERNAME') or os.environ.get('MYSQL_USERNAME')
        has_password = os.environ.get('SPRING_DATASOURCE_PASSWORD') or os.environ.get('MYSQL_PASSWORD')
        if path.is_file() or (has_user and has_password):
            return
    if path.exists():
        parser.exit(1, '本工程的 MySQL 凭据文件已存在。\n')
    username = input('请输入本工程的 MySQL 用户名：').strip()
    password = getpass.getpass('请输入 MySQL 密码（输入时不回显）：')
    if not username or not password:
        parser.exit(1, '用户名和密码不能为空。\n')

    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    # 临时文件默认仅本人可读写。两项都写完再发布，保留已有文件。
    with tempfile.NamedTemporaryFile(mode='w', encoding='ascii', dir=path.parent) as temp:
        temp.write('test.mysql.username=' + escape(username) + '\n')
        temp.write('test.mysql.password=' + escape(password) + '\n')
        temp.flush()
        os.link(temp.name, path)
    print('本机凭据已保存。')


if __name__ == '__main__':
    main()
