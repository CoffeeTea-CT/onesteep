"""系统 Python 缺少 PyYAML 时，用 macOS 随附的 Psych 读取配置数据。"""
import json
import subprocess

from .. import RunnerError


_PARSE = r'''
begin
  require 'psych'
  require 'json'
rescue LoadError
  exit 69
end

input = STDIN.binmode.read.force_encoding(Encoding::UTF_8)
if ARGV.first == 'dsh'
  class DshScanner < Psych::ScalarScanner
    def tokenize(value)
      value.match?(/\A(?:y|n|yes|no|on|off)\z/i) ? value : super
    end
  end

  class DshVisitor < Psych::Visitors::ToRuby
    DATA_TAGS = %w[str null bool int float seq map binary timestamp set omap pairs].map do |name|
      "tag:yaml.org,2002:#{name}"
    end.freeze

    def accept(node)
      tag = node.tag if node.respond_to?(:tag)
      return register(node, nil) if tag && !DATA_TAGS.include?(tag)
      super
    end
  end

  document = Psych.parse(input)
  loader = Psych::ClassLoader::Restricted.new([], [])
  value = document && DshVisitor.new(DshScanner.new(loader), loader).accept(document)
else
  value = Psych.safe_load(input, aliases: true)
end
STDOUT.binmode.write(JSON.generate(value))
'''


def load_system_yaml(text, *, dsh=False):
    # 清空 Ruby 环境，防止父进程的 RUBYOPT 或 RUBYLIB 注入代码。
    try:
        result = subprocess.run(['/usr/bin/ruby', '--disable=gems', '-e', _PARSE, 'dsh' if dsh else 'workspace'],
                                input=text.encode('utf-8'), stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                env={}, timeout=8, check=True)
    except subprocess.CalledProcessError as exc:
        if exc.returncode == 69:
            raise RunnerError('系统 Ruby 缺少 Psych 或 JSON，需使用安装了 PyYAML 的运行时') from None
        raise ValueError('系统 YAML 解析器无法读取此文档') from None
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RunnerError('读取 YAML 需要可用的 macOS 系统 Ruby，或安装有 PyYAML 的运行时') from exc
    return json.loads(result.stdout)
