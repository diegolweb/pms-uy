/* The emojis of «+» in a reaction: the usual ones, by group, written here so that
   nothing is downloaded and no library comes along. They are drawn by the device. */

/** WhatsApp's own six. */
export const QUICK = ["👍", "❤️", "😂", "😮", "😢", "🙏"]

const list = (all: string) => all.trim().split(/\s+/)

export const EMOJIS = {
  faces: list(`
    😀 😃 😄 😁 😆 😅 🤣 😂 🙂 🙃 😉 😊 😇 🥰 😍 🤩 😘 😗 😚 😙 😋 😛 😜 🤪 😝 🤗 🤭 🤫 🤔 🫡 🤨 😐 😑 😶 😏 😒 🙄 😬
    😌 😔 😪 😴 😷 🤒 🤕 🤢 🤧 🥵 🥶 🥴 😵 🤯 🤠 🥳 😎 🤓 🧐 😕 😟 🙁 😮 😯 😲 😳 🥺 😦 😨 😰 😥 😢 😭 😱 😖 😞 😓 😩
    😫 🥱 😤 😡 😠 🤬`),
  people: list(`
    👍 👎 👌 🤌 🤏 ✌️ 🤞 🤟 🤘 🤙 👈 👉 👆 👇 ☝️ ✋ 🤚 🖐️ 🖖 👋 ✊ 👊 🤛 🤜 👏 🙌 🫶 👐 🤲 🤝 🙏 ✍️ 💪 👀 🙋 🙆 🙅 🤷 🤦 🙇
    💁 👶 🧒 👦 👧 👨 👩 👴 👵 👪 💃 🕺 🚶 🏃`),
  hearts: list(`
    ❤️ 🧡 💛 💚 💙 💜 🖤 🤍 🤎 💔 ❣️ 💕 💞 💓 💗 💖 💘 💝 💯 ✅ ☑️ ✔️ ❌ ❗ ❓ ‼️ ⚠️ 🚫 ⭐ 🌟 ✨ ⚡ 🔥 💥 🎵 🎶 💤 💬 ➕ 🆗 🆒 🔝`),
  nature: list(`
    🐶 🐱 🐭 🐰 🦊 🐻 🐼 🐨 🦁 🐮 🐷 🐸 🐵 🙈 🙉 🙊 🐔 🐧 🐦 🦉 🐴 🐝 🦋 🐢 🐬 🐳 🐟 💐 🌹 🌷 🌻 🌸 🍀 🌿 🌳 🌴 🌵 🌞 🌙 ☀️
    ⛅ ☁️ 🌧️ ⛈️ ❄️ 🌈 🌊`),
  food: list(`
    ☕ 🧉 🍵 🥛 🧃 🥤 🍺 🍻 🍷 🥂 🍾 🍹 🥐 🍞 🥪 🥗 🍕 🍔 🍟 🌭 🥩 🍗 🍝 🍣 🧀 🥚 🍳 🍎 🍌 🍓 🍇 🍉 🍊 🍋 🥑 🍅 🍫 🍰 🎂 🍦 🍩 🍪`),
  travel: list(`
    🏨 🛏️ 🛁 🚿 🔑 🗝️ 🧳 🛎️ 🏖️ 🏝️ 🏊 ⛱️ 🏠 🏙️ ✈️ 🛫 🛬 🚗 🚕 🚌 🚐 🏍️ 🚲 ⛴️ ⛵ ⛽ 🅿️ 📍 🗺️ 🧭 ⏰ ⌛ 📅 🌅 🌆 🇺🇾 🇦🇷 🇧🇷 🇨🇱 🇵🇾 🇪🇸 🇺🇸`),
  things: list(`
    🎉 🎊 🎁 🎈 🏆 🥇 ⚽ 🏀 🎾 🎮 🎸 🎤 🎧 📷 📱 💻 📞 📧 ✉️ 📝 📄 📎 📌 🔍 💡 🔋 🔌 🔧 🔨 🧹 🧺 🧼 🧴 🧻 🪥 👕 👗 👟 👓 🎒 ☂️ 💰 💵 💳 🧾
    🛒 🔒 🔓 💊 🩹 ♻️`),
} as const

export type EmojiGroup = keyof typeof EMOJIS

/** ❤ and ❤️ are one: a phone may leave out the mark that gives it its colour. */
export const sameEmoji = (a: string, b: string) => a.replaceAll("\uFE0F", "") === b.replaceAll("\uFE0F", "")
