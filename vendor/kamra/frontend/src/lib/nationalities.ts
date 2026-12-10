/** Nationalities for the guest register, one list for every screen that asks
 *  (check-in, the guest's online check-in, the bill). The value stored is the
 *  nationality ("Canadian"); the country name rides along so typing "canada"
 *  finds it, and a typed country name is tidied to its nationality. Anything
 *  not on the list can still be typed. */

/** [nationality, country] */
export const NATIONALITIES: readonly (readonly [string, string])[] = [
  ["Afghan", "Afghanistan"],
  ["Albanian", "Albania"],
  ["Algerian", "Algeria"],
  ["American", "United States"],
  ["Andorran", "Andorra"],
  ["Angolan", "Angola"],
  ["Antiguan", "Antigua and Barbuda"],
  ["Argentine", "Argentina"],
  ["Armenian", "Armenia"],
  ["Australian", "Australia"],
  ["Austrian", "Austria"],
  ["Azerbaijani", "Azerbaijan"],
  ["Bahamian", "Bahamas"],
  ["Bahraini", "Bahrain"],
  ["Bangladeshi", "Bangladesh"],
  ["Barbadian", "Barbados"],
  ["Belarusian", "Belarus"],
  ["Belgian", "Belgium"],
  ["Belizean", "Belize"],
  ["Beninese", "Benin"],
  ["Bhutanese", "Bhutan"],
  ["Bolivian", "Bolivia"],
  ["Bosnian", "Bosnia and Herzegovina"],
  ["Botswanan", "Botswana"],
  ["Brazilian", "Brazil"],
  ["British", "United Kingdom"],
  ["Bruneian", "Brunei"],
  ["Bulgarian", "Bulgaria"],
  ["Burkinabe", "Burkina Faso"],
  ["Burmese", "Myanmar"],
  ["Burundian", "Burundi"],
  ["Cambodian", "Cambodia"],
  ["Cameroonian", "Cameroon"],
  ["Canadian", "Canada"],
  ["Cape Verdean", "Cape Verde"],
  ["Central African", "Central African Republic"],
  ["Chadian", "Chad"],
  ["Chilean", "Chile"],
  ["Chinese", "China"],
  ["Colombian", "Colombia"],
  ["Comorian", "Comoros"],
  ["Congolese", "Congo"],
  ["Congolese (DRC)", "Democratic Republic of the Congo"],
  ["Costa Rican", "Costa Rica"],
  ["Croatian", "Croatia"],
  ["Cuban", "Cuba"],
  ["Cypriot", "Cyprus"],
  ["Czech", "Czech Republic"],
  ["Danish", "Denmark"],
  ["Djiboutian", "Djibouti"],
  ["Dominican", "Dominican Republic"],
  ["Dominican (Dominica)", "Dominica"],
  ["Dutch", "Netherlands"],
  ["East Timorese", "Timor-Leste"],
  ["Ecuadorian", "Ecuador"],
  ["Egyptian", "Egypt"],
  ["Emirati", "United Arab Emirates"],
  ["Equatorial Guinean", "Equatorial Guinea"],
  ["Eritrean", "Eritrea"],
  ["Estonian", "Estonia"],
  ["Ethiopian", "Ethiopia"],
  ["Fijian", "Fiji"],
  ["Filipino", "Philippines"],
  ["Finnish", "Finland"],
  ["French", "France"],
  ["Gabonese", "Gabon"],
  ["Gambian", "Gambia"],
  ["Georgian", "Georgia"],
  ["German", "Germany"],
  ["Ghanaian", "Ghana"],
  ["Greek", "Greece"],
  ["Grenadian", "Grenada"],
  ["Guatemalan", "Guatemala"],
  ["Guinea-Bissauan", "Guinea-Bissau"],
  ["Guinean", "Guinea"],
  ["Guyanese", "Guyana"],
  ["Haitian", "Haiti"],
  ["Honduran", "Honduras"],
  ["Hong Konger", "Hong Kong"],
  ["Hungarian", "Hungary"],
  ["I-Kiribati", "Kiribati"],
  ["Icelandic", "Iceland"],
  ["Indian", "India"],
  ["Indonesian", "Indonesia"],
  ["Iranian", "Iran"],
  ["Iraqi", "Iraq"],
  ["Irish", "Ireland"],
  ["Israeli", "Israel"],
  ["Italian", "Italy"],
  ["Ivorian", "Côte d'Ivoire"],
  ["Jamaican", "Jamaica"],
  ["Japanese", "Japan"],
  ["Jordanian", "Jordan"],
  ["Kazakh", "Kazakhstan"],
  ["Kenyan", "Kenya"],
  ["Kittitian", "Saint Kitts and Nevis"],
  ["Kosovar", "Kosovo"],
  ["Kuwaiti", "Kuwait"],
  ["Kyrgyz", "Kyrgyzstan"],
  ["Lao", "Laos"],
  ["Latvian", "Latvia"],
  ["Lebanese", "Lebanon"],
  ["Liberian", "Liberia"],
  ["Libyan", "Libya"],
  ["Liechtensteiner", "Liechtenstein"],
  ["Lithuanian", "Lithuania"],
  ["Luxembourgish", "Luxembourg"],
  ["Macanese", "Macau"],
  ["Malagasy", "Madagascar"],
  ["Malawian", "Malawi"],
  ["Malaysian", "Malaysia"],
  ["Maldivian", "Maldives"],
  ["Malian", "Mali"],
  ["Maltese", "Malta"],
  ["Marshallese", "Marshall Islands"],
  ["Mauritanian", "Mauritania"],
  ["Mauritian", "Mauritius"],
  ["Mexican", "Mexico"],
  ["Micronesian", "Micronesia"],
  ["Moldovan", "Moldova"],
  ["Monegasque", "Monaco"],
  ["Mongolian", "Mongolia"],
  ["Montenegrin", "Montenegro"],
  ["Moroccan", "Morocco"],
  ["Mosotho", "Lesotho"],
  ["Mozambican", "Mozambique"],
  ["Namibian", "Namibia"],
  ["Nauruan", "Nauru"],
  ["Nepali", "Nepal"],
  ["New Zealander", "New Zealand"],
  ["Nicaraguan", "Nicaragua"],
  ["Nigerian", "Nigeria"],
  ["Nigerien", "Niger"],
  ["North Korean", "North Korea"],
  ["North Macedonian", "North Macedonia"],
  ["Norwegian", "Norway"],
  ["Omani", "Oman"],
  ["Pakistani", "Pakistan"],
  ["Palauan", "Palau"],
  ["Palestinian", "Palestine"],
  ["Panamanian", "Panama"],
  ["Papua New Guinean", "Papua New Guinea"],
  ["Paraguayan", "Paraguay"],
  ["Peruvian", "Peru"],
  ["Polish", "Poland"],
  ["Portuguese", "Portugal"],
  ["Qatari", "Qatar"],
  ["Romanian", "Romania"],
  ["Russian", "Russia"],
  ["Rwandan", "Rwanda"],
  ["Saint Lucian", "Saint Lucia"],
  ["Salvadoran", "El Salvador"],
  ["Samoan", "Samoa"],
  ["San Marinese", "San Marino"],
  ["Santomean", "Sao Tome and Principe"],
  ["Saudi", "Saudi Arabia"],
  ["Senegalese", "Senegal"],
  ["Serbian", "Serbia"],
  ["Seychellois", "Seychelles"],
  ["Sierra Leonean", "Sierra Leone"],
  ["Singaporean", "Singapore"],
  ["Slovak", "Slovakia"],
  ["Slovenian", "Slovenia"],
  ["Solomon Islander", "Solomon Islands"],
  ["Somali", "Somalia"],
  ["South African", "South Africa"],
  ["South Korean", "South Korea"],
  ["South Sudanese", "South Sudan"],
  ["Spanish", "Spain"],
  ["Sri Lankan", "Sri Lanka"],
  ["Sudanese", "Sudan"],
  ["Surinamese", "Suriname"],
  ["Swazi", "Eswatini"],
  ["Swedish", "Sweden"],
  ["Swiss", "Switzerland"],
  ["Syrian", "Syria"],
  ["Taiwanese", "Taiwan"],
  ["Tajik", "Tajikistan"],
  ["Tanzanian", "Tanzania"],
  ["Thai", "Thailand"],
  ["Togolese", "Togo"],
  ["Tongan", "Tonga"],
  ["Trinidadian", "Trinidad and Tobago"],
  ["Tunisian", "Tunisia"],
  ["Turkish", "Turkey"],
  ["Turkmen", "Turkmenistan"],
  ["Tuvaluan", "Tuvalu"],
  ["Ugandan", "Uganda"],
  ["Ukrainian", "Ukraine"],
  ["Uruguayan", "Uruguay"],
  ["Uzbek", "Uzbekistan"],
  ["Vanuatuan", "Vanuatu"],
  ["Venezuelan", "Venezuela"],
  ["Vietnamese", "Vietnam"],
  ["Vincentian", "Saint Vincent and the Grenadines"],
  ["Yemeni", "Yemen"],
  ["Zambian", "Zambia"],
  ["Zimbabwean", "Zimbabwe"],
]

/** Other ways a desk types a country, for tidying. */
const ALIASES: Record<string, string> = {
  usa: "American", us: "American", "united states of america": "American", america: "American",
  uk: "British", england: "British", "great britain": "British", scotland: "British", wales: "British",
  uae: "Emirati", dubai: "Emirati", holland: "Dutch", korea: "South Korean",
  britain: "British", "northern ireland": "British",
  "ivory coast": "Ivorian", "cote d'ivoire": "Ivorian", burma: "Burmese", swaziland: "Swazi",
  drc: "Congolese (DRC)", "dr congo": "Congolese (DRC)", "congo-kinshasa": "Congolese (DRC)",
  "republic of the congo": "Congolese", "congo-brazzaville": "Congolese",
  "sao tome": "Santomean", "são tomé and príncipe": "Santomean",
  "st kitts": "Kittitian", "st vincent": "Vincentian",
  "czechia": "Czech", "east timor": "East Timorese", macao: "Macanese",
}

const BY_KEY = new Map<string, string>()
for (const [nat, country] of NATIONALITIES) {
  BY_KEY.set(nat.toLowerCase(), nat)
  BY_KEY.set(country.toLowerCase(), nat)
}
for (const [alias, nat] of Object.entries(ALIASES)) BY_KEY.set(alias, nat)

/** The country (ISO 3166-1) of each nationality, to name it in the reader's language. */
const CODES: Record<string, string> = {
  Afghan: "AF", Albanian: "AL", Algerian: "DZ", American: "US", Andorran: "AD", Angolan: "AO", Antiguan: "AG",
  Argentine: "AR", Armenian: "AM", Australian: "AU", Austrian: "AT", Azerbaijani: "AZ", Bahamian: "BS",
  Bahraini: "BH", Bangladeshi: "BD", Barbadian: "BB", Belarusian: "BY", Belgian: "BE", Belizean: "BZ",
  Beninese: "BJ", Bhutanese: "BT", Bolivian: "BO", Bosnian: "BA", Botswanan: "BW", Brazilian: "BR", British: "GB",
  Bruneian: "BN", Bulgarian: "BG", Burkinabe: "BF", Burmese: "MM", Burundian: "BI", Cambodian: "KH",
  Cameroonian: "CM", Canadian: "CA", "Cape Verdean": "CV", "Central African": "CF", Chadian: "TD", Chilean: "CL",
  Chinese: "CN", Colombian: "CO", Comorian: "KM", Congolese: "CG", "Congolese (DRC)": "CD", "Costa Rican": "CR",
  Croatian: "HR", Cuban: "CU", Cypriot: "CY", Czech: "CZ", Danish: "DK", Djiboutian: "DJ", Dominican: "DO",
  "Dominican (Dominica)": "DM", Dutch: "NL", "East Timorese": "TL", Ecuadorian: "EC", Egyptian: "EG", Emirati: "AE",
  "Equatorial Guinean": "GQ", Eritrean: "ER", Estonian: "EE", Ethiopian: "ET", Fijian: "FJ", Filipino: "PH",
  Finnish: "FI", French: "FR", Gabonese: "GA", Gambian: "GM", Georgian: "GE", German: "DE", Ghanaian: "GH",
  Greek: "GR", Grenadian: "GD", Guatemalan: "GT", "Guinea-Bissauan": "GW", Guinean: "GN", Guyanese: "GY",
  Haitian: "HT", Honduran: "HN", "Hong Konger": "HK", Hungarian: "HU", "I-Kiribati": "KI", Icelandic: "IS",
  Indian: "IN", Indonesian: "ID", Iranian: "IR", Iraqi: "IQ", Irish: "IE", Israeli: "IL", Italian: "IT",
  Ivorian: "CI", Jamaican: "JM", Japanese: "JP", Jordanian: "JO", Kazakh: "KZ", Kenyan: "KE", Kittitian: "KN",
  Kosovar: "XK", Kuwaiti: "KW", Kyrgyz: "KG", Lao: "LA", Latvian: "LV", Lebanese: "LB", Liberian: "LR",
  Libyan: "LY", Liechtensteiner: "LI", Lithuanian: "LT", Luxembourgish: "LU", Macanese: "MO", Malagasy: "MG",
  Malawian: "MW", Malaysian: "MY", Maldivian: "MV", Malian: "ML", Maltese: "MT", Marshallese: "MH",
  Mauritanian: "MR", Mauritian: "MU", Mexican: "MX", Micronesian: "FM", Moldovan: "MD", Monegasque: "MC",
  Mongolian: "MN", Montenegrin: "ME", Moroccan: "MA", Mosotho: "LS", Mozambican: "MZ", Namibian: "NA",
  Nauruan: "NR", Nepali: "NP", "New Zealander": "NZ", Nicaraguan: "NI", Nigerian: "NG", Nigerien: "NE",
  "North Korean": "KP", "North Macedonian": "MK", Norwegian: "NO", Omani: "OM", Pakistani: "PK", Palauan: "PW",
  Palestinian: "PS", Panamanian: "PA", "Papua New Guinean": "PG", Paraguayan: "PY", Peruvian: "PE", Polish: "PL",
  Portuguese: "PT", Qatari: "QA", Romanian: "RO", Russian: "RU", Rwandan: "RW", "Saint Lucian": "LC",
  Salvadoran: "SV", Samoan: "WS", "San Marinese": "SM", Santomean: "ST", Saudi: "SA", Senegalese: "SN",
  Serbian: "RS", Seychellois: "SC", "Sierra Leonean": "SL", Singaporean: "SG", Slovak: "SK", Slovenian: "SI",
  "Solomon Islander": "SB", Somali: "SO", "South African": "ZA", "South Korean": "KR", "South Sudanese": "SS",
  Spanish: "ES", "Sri Lankan": "LK", Sudanese: "SD", Surinamese: "SR", Swazi: "SZ", Swedish: "SE", Swiss: "CH",
  Syrian: "SY", Taiwanese: "TW", Tajik: "TJ", Tanzanian: "TZ", Thai: "TH", Togolese: "TG", Tongan: "TO",
  Trinidadian: "TT", Tunisian: "TN", Turkish: "TR", Turkmen: "TM", Tuvaluan: "TV", Ugandan: "UG", Ukrainian: "UA",
  Uruguayan: "UY", Uzbek: "UZ", Vanuatuan: "VU", Venezuelan: "VE", Vietnamese: "VN", Vincentian: "VC", Yemeni: "YE",
  Zambian: "ZM", Zimbabwean: "ZW",
}

/** A name without its accents and capitals, to compare what somebody typed. */
export const plain = (v: string) => v.normalize("NFD").replace(/\p{M}/gu, "").trim().toLowerCase()

const named = new Map<string, { of: Map<string, string>; from: Map<string, string> }>()
/** The countries of the list in a language, both ways ("Brazilian" <-> "Brasil"). */
function countryNames(lang: string) {
  let names = named.get(lang)
  if (!names) {
    names = { of: new Map(), from: new Map() }
    try {
      const regions = new Intl.DisplayNames([lang], { type: "region" })
      for (const [nat, code] of Object.entries(CODES)) {
        const name = regions.of(code)
        if (!name || name === code) continue
        names.of.set(nat, name)
        names.from.set(plain(name), nat)
      }
    } catch {
      // a language the browser does not know: the list as it is
    }
    named.set(lang, names)
  }
  return names
}

/** The list's spelling of what was typed ("canada", "CANADIAN" -> "Canadian"),
 *  also in the language of the screen ("brasil" -> "Brazilian"); anything not
 *  on the list comes back trimmed, as typed. */
export function normalizeNationality(value: string, lang = "en"): string {
  const v = value.trim()
  return BY_KEY.get(v.toLowerCase()) ?? (lang.startsWith("en") ? v : countryNames(lang).from.get(plain(v)) ?? v)
}

/** The nationality of a country by its name, "" when the list does not have it. */
export function nationalityOf(country: string): string {
  const n = normalizeNationality(country)
  return n in CODES ? n : ""
}

/** The country (ISO 3166-1) of a nationality of the list, and back. */
export const nationalityCode = (nationality: string): string | undefined => CODES[nationality]
export const nationalityOfCode = (code: string): string =>
  Object.keys(CODES).find((n) => CODES[n] === code) ?? ""

/** A stored nationality as the screen says it: the list's own word in English,
 *  the country's name in any other language ("Uruguayan" -> "Uruguay"). */
export function nationalityName(value: string | null | undefined, lang: string): string {
  const v = normalizeNationality(value ?? "")
  return lang.startsWith("en") ? v : countryNames(lang).of.get(v) ?? v
}
