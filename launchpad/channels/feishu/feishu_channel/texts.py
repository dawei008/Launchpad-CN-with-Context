"""What the bot says. Fixed sentences: nothing here is built from what somebody typed,
and nothing but the Agent's own answer carries data."""

GROUP = "我只在单聊里回答，群里不回答数据问题。请直接给我发消息。"
TEXT_ONLY = "目前只能读文字消息。请把问题用文字发给我。"
BIND = (
    "你还没有绑定 Launchpad 账户。\n"
    "1. 在已导入 CA 的浏览器里打开控制台的“绑定飞书”页：{page}\n"
    "   （先登录控制台；不要用飞书内置的浏览器）\n"
    "2. 输入绑定码 {code}。页面上显示的飞书标识末尾应当是 {tail}，和这里一致才确认，"
    "然后重新输入密码\n"
    "3. 页面随后显示 6 位数字，把它发回这个单聊\n"
    "绑定码 10 分钟内有效。6 位数字只发给我，不要发给任何人，也不要发到群里。"
)
BOUND = (
    "绑定完成：账户 {username}，有效至 {expires}。现在可以直接提问。\n"
    "如果这不是你的账户，请立即发送“解绑”。在控制台退出登录也会解除绑定。"
)
NOT_CONFIRMED = (
    "还没有人在控制台确认这次绑定。请先在“绑定飞书”页完成确认，"
    "再把页面显示的 6 位数字发给我。"
)
NUMBER_WRONG = "数字不对，还可以再试 {tries} 次。请发送“绑定飞书”页上显示的 6 位数字。"
REQUEST_OVER = "这次绑定已经失效。发送“绑定”重新开始。"
ENDED = "你的绑定已经失效（到期、在控制台退出登录、账户被停用或被解除）。发送“绑定”重新绑定。"
UNBOUND = "已解绑。之后提问需要重新绑定。"
UNBIND_FAILED = (
    "没有解绑成：暂时连不上 Launchpad，你的绑定还在。请稍后再发一次“解绑”，"
    "或者到控制台的“API 访问”页撤销这条飞书绑定。"
)
NOTHING_BOUND = "你现在没有绑定。"
WHOAMI = "当前绑定：账户 {username}，有效至 {expires}。"
NEW = "已开始新对话。"
LATE = "这条消息到得太晚，没有回答。请重新发送。"
BUSY = "问得太快了，请稍后再试。"
FAILED = "这次没有答上来（{code}）。"
UNAVAILABLE = "暂时连不上 Launchpad，请稍后再试。"
ANSWER_HELD = (
    "这一句已经问到了，但发出答案之前没能确认你的绑定仍然有效（暂时连不上 Launchpad），"
    "所以没有发出。你的绑定没有变，请稍后再问一次。"
)
NUMBER_FORMAT = "请直接发送“绑定飞书”页上显示的 6 位数字，不带空格和别的字符。"
TRUNCATED = "\n\n（回答过长，后面的部分没有发出。）"
HELP = "直接发文字提问。其他指令：绑定、解绑、我是谁、新对话。"
# the one message the bot sends without being written to: to the sender an account was
# bound to before it was bound to another sender. Fixed, no data, no name.
REPLACED = (
    "提醒：你在这个机器人上绑定的 Launchpad 账户刚刚被绑定到了另一个飞书用户，"
    "你这边的绑定已经解除。如果这不是你本人的操作，请立即到控制台的“API 访问”页"
    "撤销名下的飞书绑定，并联系管理员。"
)

COMMANDS_UNBIND = ("解绑", "/unbind")
COMMANDS_BIND = ("绑定", "/bind")
COMMANDS_WHOAMI = ("我是谁", "/whoami")
COMMANDS_NEW = ("新对话", "/new")
COMMANDS_HELP = ("帮助", "/help")
