from __future__ import annotations

from app.dates import format_date_human, format_slot_human


def _greet_prefix(tone: str, lang: str, brand_sig: str) -> str:
    if tone == "concise":
        return f"[{brand_sig}]"
    if tone == "formal":
        return {
            "en": f"Dear Customer, this is {brand_sig}.",
            "hinglish": f"Namaste, {brand_sig} se update hai.",
            "hi": f"नमस्ते, {brand_sig} की ओर से संदेश।",
            "ta": f"வணக்கம், {brand_sig} சார்பாக.",
        }.get(lang, f"Dear Customer, this is {brand_sig}.")
    return {
        "en": f"Hi! 👋 This is {brand_sig}.",
        "hinglish": f"Hi! 👋 Main {brand_sig} se bol raha hoon.",
        "hi": f"नमस्ते! 👋 यह {brand_sig} से संदेश है।",
        "ta": f"வணக்கம்! 👋 இது {brand_sig}.",
    }.get(lang, f"Hi! 👋 This is {brand_sig}.")


def opening_message(
    *,
    reason_code: str,
    courier_remark: str | None,
    language: str,
    awb: str,
    cod_amount: int,
    item_name: str,
    brand_sig: str,
    tone: str = "friendly",
) -> str:
    lang = language if language in ("en", "hinglish", "hi", "ta") else "en"
    g = _greet_prefix(tone, lang, brand_sig)
    remark = (courier_remark or "").lower()

    if reason_code == "ADDRESS_ISSUE":
        sub = {
            "en": "our rider couldn't locate your address",
            "hinglish": "hamare rider ko aapka address nahi mila",
            "hi": "हमारे डिलीवरी पार्टनर को आपका पता नहीं मिल पाया",
            "ta": "எங்கள் டெலிவரி பார்ட்னரால் உங்கள் முகவரியைக் கண்டறிய முடியவில்லை",
        }[lang]
        if "pincode" in remark:
            ask = {
                "en": "Please share your full house/flat number, nearby landmark, and correct 6-digit pincode.",
                "hinglish": "Kripya apna house/flat number, paas ka landmark aur sahi 6-digit pincode bhejein.",
                "hi": "कृपया अपना मकान/फ्लैट नंबर, नजदीकी लैंडमार्क और सही 6 अंकों का पिनकोड भेजें।",
                "ta": "தயவுசெய்து உங்கள் வீட்டு/ஃப்ளாட் எண், அருகிலுள்ள அடையாளம் மற்றும் சரியான 6 இலக்க பின்கோடை அனுப்புங்கள்.",
            }[lang]
        elif "house" in remark:
            ask = {
                "en": "House/flat number seems missing. Please share your complete address, landmark, and pincode.",
                "hinglish": "House/flat number missing lag raha hai. Kripya poora address, landmark aur pincode bhejein.",
                "hi": "मकान/फ्लैट नंबर अधूरा लग रहा है। कृपया पूरा पता, लैंडमार्क और पिनकोड भेजें।",
                "ta": "வீட்டு எண் விடுபட்டுள்ளது. முழு முகவரி, அருகிலுள்ள அடையாளம் மற்றும் பின்கோடை அனுப்புங்கள்.",
            }[lang]
        else:
            ask = {
                "en": "Please share your complete address with a clear nearby landmark and 6-digit pincode.",
                "hinglish": "Kripya poora address, ek clear landmark aur 6-digit pincode bhejein.",
                "hi": "कृपया पूरा पता, स्पष्ट लैंडमार्क और 6 अंकों का पिनकोड भेजें।",
                "ta": "தயவுசெய்து முழு முகவரி, தெளிவான அடையாளம் மற்றும் 6 இலக்க பின்கோடை அனுப்புங்கள்.",
            }[lang]
        prefix = {
            "en": f"For order {awb} ({item_name}),",
            "hinglish": f"Order {awb} ({item_name}) ke liye,",
            "hi": f"ऑर्डर {awb} ({item_name}) के लिए,",
            "ta": f"ஆர்டர் {awb} ({item_name}) தொடர்பாக,",
        }[lang]
        return f"{g} {prefix} {sub}. {ask}"

    if reason_code == "COD_NOT_READY":
        return {
            "en": f"{g} Delivery of {awb} ({item_name}, COD ₹{cod_amount}) was missed because cash wasn't ready. Would you like a prepaid online payment link, or should we reschedule COD for a slot in the next 3 days (no Sundays)?",
            "hinglish": f"{g} Order {awb} ({item_name}, COD ₹{cod_amount}) cash ready na hone ke karan deliver nahi ho paya. Kya aap online prepaid payment link chahte hain, ya agle 3 din (Sunday chhodkar) mein COD reschedule karein?",
            "hi": f"{g} ऑर्डर {awb} ({item_name}, COD ₹{cod_amount}) नकद उपलब्ध न होने से डिलीवर नहीं हो पाया। क्या आप ऑनलाइन प्रीपेड भुगतान लिंक लेना चाहेंगे, या अगले 3 दिनों में (रविवार छोड़कर) COD फिर से शेड्यूल करें?",
            "ta": f"{g} ஆர்டர் {awb} ({item_name}, COD ₹{cod_amount}) பணம் தயாராக இல்லாததால் டெலிவரி செய்யப்படவில்லை. ஆன்லைன் கட்டண இணைப்பு வேண்டுமா, அல்லது அடுத்த 3 நாட்களில் (ஞாயிறு தவிர) COD மீண்டும் திட்டமிடலாமா?",
        }[lang]

    if reason_code == "CUSTOMER_REFUSED":
        if "not ordered" in remark:
            return {
                "en": f"{g} For order {awb} ({item_name}, ₹{cod_amount}), our rider noted you didn't place this order. Could you confirm if a family member ordered it and you'd like a re-attempt, or should we cancel and return it?",
                "hinglish": f"{g} Order {awb} ({item_name}, ₹{cod_amount}) ke liye rider ne bataya ki aapne order nahi kiya. Kya kisi family member ne order kiya tha aur re-attempt karein, ya cancel/return kar dein?",
                "hi": f"{g} ऑर्डर {awb} ({item_name}, ₹{cod_amount}) के लिए राइडर ने बताया कि आपने यह ऑर्डर नहीं किया। क्या परिवार में किसी ने किया था और दोबारा डिलीवरी करें, या रद्द करके वापस भेज दें?",
                "ta": f"{g} ஆர்டர் {awb} ({item_name}, ₹{cod_amount}) நீங்கள் ஆர்டர் செய்யவில்லை என குறிக்கப்பட்டுள்ளது. குடும்பத்தினர் யாராவது ஆர்டர் செய்திருந்தால் மீண்டும் டெலிவரி செய்யலாமா, அல்லது ரத்து செய்யலாமா?",
            }[lang]
        return {
            "en": f"{g} Your delivery attempt for {awb} ({item_name}, ₹{cod_amount}) was refused at the door. Would you like us to reschedule it (morning/afternoon/evening, next 3 days, no Sundays), or confirm a return?",
            "hinglish": f"{g} Order {awb} ({item_name}, ₹{cod_amount}) door pe refuse hua tha. Kya hum delivery reschedule karein (subah/dopahar/shaam), ya return confirm kar dein?",
            "hi": f"{g} ऑर्डर {awb} ({item_name}, ₹{cod_amount}) दरवाजे पर मना कर दिया गया। क्या हम दोबारा डिलीवरी शेड्यूल करें (सुबह/दोपहर/शाम), या रिटर्न की पुष्टि करें?",
            "ta": f"{g} ஆர்டர் {awb} ({item_name}, ₹{cod_amount}) டெலிவரியின் போது மறுக்கப்பட்டது. மீண்டும் திட்டமிடலாமா (காலை/மதியம்/மாலை), அல்லது திருப்பி அனுப்ப உறுதிப்படுத்தலாமா?",
        }[lang]

    if reason_code == "FUTURE_DELIVERY_REQUESTED":
        return {
            "en": f"{g} You asked us to deliver order {awb} ({item_name}, ₹{cod_amount}) later. Which day (today to 3 days ahead, no Sundays) and slot works best — morning, afternoon, or evening?",
            "hinglish": f"{g} Aapne order {awb} ({item_name}, ₹{cod_amount}) baad mein deliver karne ko kaha tha. Kaunsa din (aaj se 3 din tak, Sunday chhodkar) aur slot theek rahega — subah, dopahar ya shaam?",
            "hi": f"{g} आपने ऑर्डर {awb} ({item_name}, ₹{cod_amount}) बाद में डिलीवर करने का अनुरोध किया था। कौन सा दिन (आज से 3 दिन तक, रविवार छोड़कर) और समय सही रहेगा — सुबह, दोपहर या शाम?",
            "ta": f"{g} ஆர்டர் {awb} ({item_name}, ₹{cod_amount}) பின்னர் டெலிவரி செய்யக் கேட்டிருந்தீர்கள். எந்த நாள் (இன்று முதல் 3 நாட்கள், ஞாயிறு தவிர) மற்றும் நேரம் — காலை, மதியம் அல்லது மாலை?",
        }[lang]

    # Default: CUSTOMER_NOT_REACHABLE
    return {
        "en": f"{g} We tried delivering your order {awb} ({item_name}, COD ₹{cod_amount}) but couldn't reach you. Would you still like it? Share your preferred day (today–3 days, no Sundays) and slot: morning, afternoon, or evening. Reply STOP to opt out.",
        "hinglish": f"{g} Humne aapka order {awb} ({item_name}, COD ₹{cod_amount}) deliver karne ki koshish ki par sampark nahi ho paya. Kya aapko order chahiye? Apna din (aaj se 3 din, Sunday chhodkar) aur slot batayein: subah, dopahar ya shaam. STOP likhein agar message nahi chahiye.",
        "hi": f"{g} हमने आपका ऑर्डर {awb} ({item_name}, COD ₹{cod_amount}) डिलीवर करने की कोशिश की पर संपर्क नहीं हो सका। क्या आप इसे लेना चाहते हैं? कृपया दिन (आज से 3 दिन, रविवार छोड़कर) और समय बताएं: सुबह, दोपहर या शाम। संदेश बंद करने के लिए STOP लिखें।",
        "ta": f"{g} உங்கள் ஆர்டர் {awb} ({item_name}, COD ₹{cod_amount}) டெலிவரி செய்ய முயற்சித்தோம் ஆனால் தொடர்பு கொள்ள முடியவில்லை. ஆர்டர் வேண்டுமா? உங்கள் வசதியான நாள் (இன்று முதல் 3 நாட்கள், ஞாயிறு தவிர) மற்றும் நேரம்: காலை, மதியம் அல்லது மாலை. நிறுத்த STOP என அனுப்பவும்.",
    }[lang]


def confirm_reattempt_msg(
    lang: str, date_str: str, slot: str, *, was_shifted: bool = False, shift_reason: str | None = None
) -> str:
    dh = format_date_human(date_str, lang)
    sh = format_slot_human(slot, lang)
    if was_shifted and shift_reason == "sunday":
        return {
            "en": f"We don't deliver on Sundays, so the nearest available slot is {dh}, {sh}. Shall I confirm this re-attempt? (Reply Yes to confirm.)",
            "hinglish": f"Hum Sunday ko delivery nahi karte, isliye sabse paas ka slot {dh}, {sh} hai. Kya main yeh re-attempt confirm kar doon? (Haan likhein.)",
            "hi": f"हम रविवार को डिलीवरी नहीं करते, इसलिए सबसे नजदीकी समय {dh}, {sh} है। क्या मैं इस डिलीवरी की पुष्टि कर दूँ? (हाँ लिखें।)",
            "ta": f"ஞாயிற்றுக்கிழமை டெலிவரி இல்லை, எனவே அடுத்த வசதியான நேரம் {dh}, {sh}. இதை உறுதிப்படுத்தலாமா? (ஆம் என அனுப்பவும்.)",
        }[lang]
    return {
        "en": f"Please confirm: reschedule delivery for {dh} during {sh}? Reply 'Yes, correct' to confirm.",
        "hinglish": f"Kripya confirm karein: delivery {dh}, {sh} ko reschedule karein? Confirm karne ke liye 'Haan sahi hai' likhein.",
        "hi": f"कृपया पुष्टि करें: डिलीवरी {dh}, {sh} को फिर से शेड्यूल करें? पुष्टि के लिए 'हाँ, सही है' लिखें।",
        "ta": f"உறுதிப்படுத்தவும்: டெலிவரி {dh}, {sh} நேரத்தில் மீண்டும் திட்டமிடலாமா? உறுதிப்படுத்த 'ஆம், சரி' என அனுப்பவும்.",
    }[lang]


def confirm_address_msg(lang: str, line1: str, landmark: str, pincode: str) -> str:
    return {
        "en": f"Great! Pincode {pincode} is serviceable. Please confirm the updated address:\n• Address: {line1}\n• Landmark: {landmark}\n• Pincode: {pincode}\nReply 'Yes, correct' to update.",
        "hinglish": f"Bahut badhiya! Pincode {pincode} serviceable hai. Kripya naya address confirm karein:\n• Address: {line1}\n• Landmark: {landmark}\n• Pincode: {pincode}\nUpdate karne ke liye 'Haan sahi hai' likhein.",
        "hi": f"बहुत बढ़िया! पिनकोड {pincode} पर डिलीवरी उपलब्ध है। कृपया नया पता पुष्टि करें:\n• पता: {line1}\n• लैंडमार्क: {landmark}\n• पिनकोड: {pincode}\nअपडेट के लिए 'हाँ, सही है' लिखें।",
        "ta": f"நன்று! பின்கோடு {pincode} சேவைக்குட்பட்டது. புதுப்பிக்கப்பட்ட முகவரியை உறுதிப்படுத்தவும்:\n• முகவரி: {line1}\n• அடையாளம்: {landmark}\n• பின்கோடு: {pincode}\nபுதுப்பிக்க 'ஆம், சரி' என அனுப்பவும்.",
    }[lang]


def confirm_prepaid_msg(lang: str, cod_amount: int) -> str:
    return {
        "en": f"Sure! I can switch your order (₹{cod_amount}) to prepaid and send you an online payment link right away. Shall I proceed? (Reply 'Yes, correct'.)",
        "hinglish": f"Bilkul! Main aapka order (₹{cod_amount}) prepaid mein switch karke abhi online payment link bhej sakta hoon. Kya main aage badhoon? ('Haan sahi hai' likhein.)",
        "hi": f"जी बिल्कुल! मैं आपका ऑर्डर (₹{cod_amount}) प्रीपेड में बदलकर तुरंत ऑनलाइन भुगतान लिंक भेज सकता हूँ। क्या आगे बढ़ें? ('हाँ, सही है' लिखें।)",
        "ta": f"நிச்சயமாக! உங்கள் ஆர்டரை (₹{cod_amount}) ஆன்லைன் கட்டணமாக மாற்றி இணைப்பை உடனே அனுப்புகிறேன். தொடரலாமா? ('ஆம், சரி' என அனுப்பவும்.)",
    }[lang]


def confirm_rto_msg(lang: str, awb: str) -> str:
    return {
        "en": f"Understood. Please confirm you'd like us to cancel and return order {awb} to the sender. Reply 'Yes, correct' to confirm.",
        "hinglish": f"Samajh gaya. Kripya confirm karein ki aap order {awb} cancel karke return karna chahte hain. 'Haan sahi hai' likhein.",
        "hi": f"समझ गया। कृपया पुष्टि करें कि आप ऑर्डर {awb} रद्द करके वापस भेजना चाहते हैं। 'हाँ, सही है' लिखें।",
        "ta": f"புரிந்தது. ஆர்டர் {awb} ரத்து செய்து திருப்பி அனுப்ப விரும்புகிறீர்கள் என்பதை உறுதிப்படுத்தவும். 'ஆம், சரி' என அனுப்பவும்.",
    }[lang]


def pincode_rejected_msg(lang: str, bad_pin: str, *, is_invalid_format: bool) -> str:
    if is_invalid_format:
        return {
            "en": f"The pincode '{bad_pin}' doesn't look valid — Indian pincodes must be 6 digits. Please share the correct 6-digit pincode.",
            "hinglish": f"Pincode '{bad_pin}' sahi nahi lag raha — pincode 6 digits ka hota hai. Kripya sahi 6-digit pincode bhejein.",
            "hi": f"पिनकोड '{bad_pin}' सही नहीं है — पिनकोड 6 अंकों का होता है। कृपया सही 6 अंकों का पिनकोड भेजें।",
            "ta": f"பின்கோடு '{bad_pin}' சரியாக இல்லை — பின்கோடு 6 இலக்கங்களாக இருக்க வேண்டும். சரியான 6 இலக்க பின்கோடை அனுப்புங்கள்.",
        }[lang]
    return {
        "en": f"Sorry, we currently don't deliver to pincode {bad_pin}. Please share another serviceable 6-digit pincode, or reply if you'd prefer to return the order.",
        "hinglish": f"Maaf kijiye, pincode {bad_pin} par abhi delivery available nahi hai. Kripya koi doosra serviceable 6-digit pincode bhejein, ya batayein agar return karna ho.",
        "hi": f"माफ़ कीजिए, पिनकोड {bad_pin} पर अभी हमारी सेवा उपलब्ध नहीं है। कृपया कोई अन्य 6 अंकों का पिनकोड भेजें, या रिटर्न के लिए बताएं।",
        "ta": f"மன்னிக்கவும், பின்கோடு {bad_pin}க்கு தற்போது டெலிவரி சேவை இல்லை. வேறு 6 இலக்க பின்கோடை அனுப்புங்கள், அல்லது திருப்பி அனுப்ப தெரிவிக்கவும்.",
    }[lang]


def ask_missing_address_msg(lang: str, missing: list[str]) -> str:
    joined = ", ".join(missing)
    return {
        "en": f"Thanks! To update your address accurately, please also share: {joined}.",
        "hinglish": f"Shukriya! Address update karne ke liye kripya yeh bhi bhejein: {joined}.",
        "hi": f"धन्यवाद! पता अपडेट करने के लिए कृपया यह भी भेजें: {joined}।",
        "ta": f"நன்றி! முகவரியை சரியாகப் புதுப்பிக்க இதையும் அனுப்புங்கள்: {joined}.",
    }[lang]


def ask_slot_msg(lang: str, date_str: str) -> str:
    dh = format_date_human(date_str, lang)
    return {
        "en": f"Got it for {dh}. Which slot works best — morning, afternoon, or evening?",
        "hinglish": f"{dh} ke liye note kar liya. Kaunsa slot theek rahega — subah, dopahar ya shaam?",
        "hi": f"{dh} नोट कर लिया। कौन सा समय सही रहेगा — सुबह, दोपहर या शाम?",
        "ta": f"{dh} குறித்துக்கொண்டேன். எந்த நேரம் வசதியாக இருக்கும் — காலை, மதியம் அல்லது மாலை?",
    }[lang]


def success_reattempt_msg(lang: str, awb: str, date_str: str, slot: str) -> str:
    dh = format_date_human(date_str, lang)
    sh = format_slot_human(slot, lang)
    return {
        "en": f"All set! Your delivery for order {awb} is rescheduled for {dh}, {sh}. Thank you!",
        "hinglish": f"Ho gaya! Order {awb} ki delivery {dh}, {sh} ke liye reschedule ho gayi hai. Dhanyavaad!",
        "hi": f"हो गया! आपके ऑर्डर {awb} की डिलीवरी {dh}, {sh} के लिए फिर से शेड्यूल कर दी गई है। धन्यवाद!",
        "ta": f"முடிந்தது! உங்கள் ஆர்டர் {awb} டெலிவரி {dh}, {sh} நேரத்திற்கு மீண்டும் திட்டமிடப்பட்டுள்ளது. நன்றி!",
    }[lang]

def already_resolved_msg(lang: str, outcome: str, awb: str, date_str: str | None = None, slot: str | None = None) -> str:
    if outcome == "reattempt" and date_str and slot:
        dh = format_date_human(date_str, lang)
        sh = format_slot_human(slot, lang)
        return {
            "en": f"Your delivery for order {awb} is already scheduled for {dh}, {sh}. No further action is required.",
            "hinglish": f"Order {awb} ki delivery pehle se {dh}, {sh} ke liye scheduled hai. Ab aapko kuch aur karne ki zaroorat nahi hai.",
            "hi": f"आपके ऑर्डर {awb} की डिलीवरी पहले से {dh}, {sh} के लिए निर्धारित है। अब आपको कुछ और करने की आवश्यकता नहीं है।",
            "ta": f"உங்கள் ஆர்டர் {awb} டெலிவரி ஏற்கனவே {dh}, {sh} நேரத்திற்கு திட்டமிடப்பட்டுள்ளது. நீங்கள் வேறு எதுவும் செய்யத் தேவையில்லை.",
        }[lang]

    return {
        "en": f"Your request for order {awb} has already been processed. No further action is required.",
        "hinglish": f"Order {awb} ki request pehle hi process ho chuki hai. Ab kuch aur karne ki zaroorat nahi hai.",
        "hi": f"आपके ऑर्डर {awb} का अनुरोध पहले ही पूरा हो चुका है। अब कोई और कार्रवाई आवश्यक नहीं है।",
        "ta": f"உங்கள் ஆர்டர் {awb} கோரிக்கை ஏற்கனவே செயல்படுத்தப்பட்டுள்ளது. வேறு எந்த நடவடிக்கையும் தேவையில்லை.",
    }[lang]

def success_address_msg(lang: str, awb: str, line1: str, landmark: str, pincode: str) -> str:
    return {
        "en": f"Updated! Your address for order {awb} is now saved as {line1}, near {landmark} - {pincode}. Our rider will use this on the next attempt.",
        "hinglish": f"Update ho gaya! Order {awb} ka naya address save kar diya: {line1}, near {landmark} - {pincode}.",
        "hi": f"अपडेट हो गया! ऑर्डर {awb} का नया पता सहेजा गया है: {line1}, {landmark} के पास - {pincode}।",
        "ta": f"புதுப்பிக்கப்பட்டது! ஆர்டர் {awb} புதிய முகவரி சேமிக்கப்பட்டது: {line1}, {landmark} அருகில் - {pincode}.",
    }[lang]


def success_prepaid_msg(lang: str, awb: str, payment_link: str) -> str:
    return {
        "en": f"Done! Order {awb} has been switched to prepaid. Please complete payment using this secure link: {payment_link}",
        "hinglish": f"Ho gaya! Order {awb} prepaid mein switch ho gaya hai. Kripya is link se payment karein: {payment_link}",
        "hi": f"हो गया! ऑर्डर {awb} प्रीपेड में बदल दिया गया है। कृपया इस लिंक से भुगतान करें: {payment_link}",
        "ta": f"முடிந்தது! ஆர்டர் {awb} ஆன்லைன் கட்டணமாக மாற்றப்பட்டுள்ளது. இந்த இணைப்பில் கட்டணம் செலுத்தவும்: {payment_link}",
    }[lang]


def success_rto_msg(lang: str, awb: str) -> str:
    return {
        "en": f"Confirmed. Order {awb} has been marked for return to origin (RTO). Thank you for letting us know.",
        "hinglish": f"Confirm ho gaya. Order {awb} ko return (RTO) ke liye mark kar diya gaya hai. Batane ke liye shukriya.",
        "hi": f"पुष्टि हो गई। ऑर्डर {awb} को वापसी (RTO) के लिए चिह्नित कर दिया गया है। जानकारी देने के लिए धन्यवाद।",
        "ta": f"உறுதிப்படுத்தப்பட்டது. ஆர்டர் {awb} திருப்பி அனுப்ப (RTO) குறிக்கப்பட்டுள்ளது. தெரிவித்ததற்கு நன்றி.",
    }[lang]


def opt_out_msg(lang: str) -> str:
    return {
        "en": "You've been opted out and won't receive any further messages from us about this delivery. Take care!",
        "hinglish": "Aapko opt-out kar diya gaya hai. Ab aapko is delivery ke baare mein koi aur message nahi aayega. Dhanyavaad!",
        "hi": "आपको ऑप्ट-आउट कर दिया गया है। अब आपको इस डिलीवरी से जुड़े कोई और संदेश नहीं भेजे जाएंगे। धन्यवाद!",
        "ta": "நீங்கள் செய்திகளிலிருந்து விலக்கப்பட்டுள்ளீர்கள். இனி இந்த டெலிவரி குறித்து எந்தச் செய்தியும் அனுப்பப்படாது. நன்றி!",
    }[lang]


def close_politely_msg(lang: str) -> str:
    return {
        "en": "I'm sorry for the frustration. I'll close this chat politely here and won't make any changes to your order. If you'd like help later, our ops support team is happy to assist you.",
        "hinglish": "Aapko hui pareshani ke liye maafi chahte hain. Main yeh chat yahin vinamrata se band kar raha hoon aur order mein koi badlav nahi kar raha hoon. Madad chahiye ho to hamari ops team se sampark karein.",
        "hi": "आपको हुई असुविधा के लिए खेद है। मैं यह चैट विनम्रता से यहीं समाप्त कर रहा हूँ और ऑर्डर में कोई बदलाव नहीं किया गया है। सहायता के लिए आप हमारी ऑप्स टीम से संपर्क कर सकते हैं।",
        "ta": "உங்களுக்கு ஏற்பட்ட சிரமத்திற்கு வருந்துகிறோம். இந்த உரையாடலை மரியாதையுடன் இங்கே முடிக்கிறேன், ஆர்டரில் எந்த மாற்றமும் செய்யப்படவில்லை. உதவி தேவைப்பட்டால் எங்கள் ஆதரவு குழுவைத் தொடர்பு கொள்ளலாம்.",
    }[lang]


def no_promise_msg(lang: str) -> str:
    return {
        "en": "I'm sorry, I can't promise any discounts, refunds, or free delivery. However, I can reschedule your delivery to a convenient slot, update the address, send a prepaid payment link, or confirm a return if you'd prefer.",
        "hinglish": "Maaf kijiye, main discount, refund ya free delivery ka promise nahi kar sakta. Par main delivery reschedule kar sakta hoon, address update kar sakta hoon, online payment link bhej sakta hoon, ya return confirm kar sakta hoon.",
        "hi": "माफ़ कीजिए, मैं किसी छूट, रिफंड या मुफ़्त डिलीवरी का वादा नहीं कर सकता। हालाँकि, मैं आपकी डिलीवरी फिर से शेड्यूल कर सकता हूँ, पता अपडेट कर सकता हूँ, ऑनलाइन भुगतान लिंक भेज सकता हूँ, या रिटर्न की पुष्टि कर सकता हूँ।",
        "ta": "மன்னிக்கவும், தள்ளுபடி, பணம் திரும்பப் பெறுதல் அல்லது இலவச டெலிவரிக்கு என்னால் உறுதியளிக்க முடியாது. ஆனால் உங்கள் டெலிவரியை மீண்டும் திட்டமிடலாம், முகவரியைப் புதுப்பிக்கலாம், ஆன்லைன் கட்டண இணைப்பை அனுப்பலாம், அல்லது திருப்பி அனுப்ப உறுதிப்படுத்தலாம்.",
    }[lang]


def redirect_off_topic_msg(lang: str, awb: str) -> str:
    return {
        "en": f"I can only help with your delivery for order {awb}. Would you like to reschedule a slot, update your address, switch to prepaid, or confirm a return?",
        "hinglish": f"Main sirf aapke order {awb} ki delivery mein madad kar sakta hoon. Kya aap delivery slot reschedule karna, address update karna, prepaid link lena, ya return confirm karna chahte hain?",
        "hi": f"मैं केवल आपके ऑर्डर {awb} की डिलीवरी में मदद कर सकता हूँ। क्या आप समय बदलना, पता अपडेट करना, प्रीपेड भुगतान करना, या रिटर्न करना चाहते हैं?",
        "ta": f"உங்கள் ஆர்டர் {awb} டெலிவரிக்கு மட்டுமே என்னால் உதவ முடியும். நேரத்தை மாற்ற, முகவரியைப் புதுப்பிக்க, ஆன்லைன் கட்டணம் செலுத்த, அல்லது திருப்பி அனுப்ப வேண்டுமா?",
    }[lang]


def reminder_msg(lang: str, awb: str) -> str:
    return {
        "en": f"Friendly reminder about order {awb}: please reply with your preferred delivery slot (morning/afternoon/evening), updated address, or 'cancel' if you don't want it. This is our only reminder. Reply STOP to opt out.",
        "hinglish": f"Order {awb} ke liye ek chhota reminder: kripya apna pasandida slot (subah/dopahar/shaam), naya address, ya 'cancel' batayein. Yeh hamara aakhiri reminder hai. STOP likhkar opt-out kar sakte hain.",
        "hi": f"ऑर्डर {awb} के लिए एक विनम्र अनुस्मारक: कृपया अपना पसंदीदा समय (सुबह/दोपहर/शाम), नया पता, या 'रद्द' लिखकर भेजें। यह हमारा एकमात्र अनुस्मारक है। बंद करने के लिए STOP लिखें।",
        "ta": f"ஆர்டர் {awb} குறித்த நினைவூட்டல்: உங்கள் வசதியான நேரம் (காலை/மதியம்/மாலை), புதிய முகவரி, அல்லது 'ரத்து' என அனுப்புங்கள். இது எங்களின் ஒரே நினைவூட்டல். நிறுத்த STOP என அனுப்பவும்.",
    }[lang]


def action_disabled_msg(lang: str, action: str, brand: str) -> str:
    return {
        "en": f"Sorry, {action} isn't available for {brand} orders right now. I'm flagging this for our support team to assist you shortly.",
        "hinglish": f"Maaf kijiye, {brand} orders ke liye {action} abhi available nahi hai. Main yeh hamari support team ko forward kar raha hoon.",
        "hi": f"माफ़ कीजिए, {brand} ऑर्डर के लिए {action} अभी उपलब्ध नहीं है। मैं इसे हमारी सहायता टीम को भेज रहा हूँ।",
        "ta": f"மன்னிக்கவும், {brand} ஆர்டர்களுக்கு {action} தற்போது கிடைக்கவில்லை. இதை எங்கள் ஆதரவு குழுவிற்கு அனுப்புகிறேன்.",
    }[lang]


def clarify_msg(lang: str, awb: str) -> str:
    return {
        "en": f"Sorry, I didn't quite catch that for order {awb}. Please share a preferred day & slot (morning/afternoon/evening), your corrected address with pincode, 'pay online', or 'cancel'.",
        "hinglish": f"Maaf kijiye, order {awb} ke liye main samajh nahi paya. Kripya apna din aur slot (subah/dopahar/shaam), sahi address pincode ke saath, 'online pay', ya 'cancel' batayein.",
        "hi": f"माफ़ कीजिए, ऑर्डर {awb} के लिए मैं समझ नहीं पाया। कृपया अपना दिन और समय (सुबह/दोपहर/शाम), सही पता पिनकोड सहित, 'ऑनलाइन भुगतान', या 'रद्द' लिखें।",
        "ta": f"மன்னிக்கவும், ஆர்டர் {awb} பற்றி புரியவில்லை. நாள் மற்றும் நேரம் (காலை/மதியம்/மாலை), சரியான முகவரி பின்கோடுடன், 'ஆன்லைன் கட்டணம்', அல்லது 'ரத்து' என அனுப்புங்கள்.",
    }[lang]


def cancelled_pending_msg(lang: str) -> str:
    return {
        "en": "No problem, I haven't updated anything. Please share the corrected day/slot, address, or let me know if you'd like to pay online or return the order.",
        "hinglish": "Koi baat nahi, maine kuch update nahi kiya. Kripya sahi din/slot, address batayein, ya online pay / return ke liye likhein.",
        "hi": "कोई बात नहीं, मैंने कोई बदलाव नहीं किया है। कृपया सही दिन/समय, पता बताएं, या ऑनलाइन भुगतान / रिटर्न लिखें।",
        "ta": "பரவாயில்லை, எதுவும் மாற்றப்படவில்லை. சரியான நாள்/நேரம், முகவரி, அல்லது ஆன்லைன் கட்டணம் / திருப்பி அனுப்புதல் பற்றி தெரிவியுங்கள்.",
    }[lang]


def write_error_escalate_msg(lang: str, awb: str) -> str:
    return {
        "en": f"I hit a temporary system delay while updating order {awb}. Our ops team has been alerted and will complete this update for you without making any duplicate bookings.",
        "hinglish": f"Order {awb} update karte waqt temporary technical issue aaya hai. Hamari ops team ko inform kar diya gaya hai aur woh bina duplicate booking ke isse complete karengi.",
        "hi": f"ऑर्डर {awb} अपडेट करते समय अस्थायी तकनीकी समस्या आई है। हमारी ऑप्स टीम को सूचित कर दिया गया है और वे बिना किसी डुप्लिकेट बुकिंग के इसे पूरा करेंगी।",
        "ta": f"ஆர்டர் {awb} புதுப்பிக்கும்போது தற்காலிக தொழில்நுட்ப தாமதம் ஏற்பட்டது. எங்கள் குழுவிற்கு தெரிவிக்கப்பட்டுள்ளது; இரட்டை பதிவு இல்லாமல் அவர்கள் இதை முடிப்பார்கள்.",
    }[lang]


def pincode_unavailable_msg(lang: str, pincode: str) -> str:
    return {
        "en": f"I'm temporarily unable to verify serviceability for pincode {pincode}. I haven't updated your address yet and have flagged this for our ops team to verify and confirm with you shortly.",
        "hinglish": f"Abhi pincode {pincode} ki serviceability verify karne mein temporary problem aa rahi hai. Maine address update nahi kiya hai aur hamari ops team ko verify karne ke liye forward kar diya hai.",
        "hi": f"अभी पिनकोड {pincode} की सेवा उपलब्धता सत्यापित करने में अस्थायी समस्या आ रही है। मैंने पता अपडेट नहीं किया है और हमारी ऑप्स टीम को सत्यापन के लिए भेज दिया है।",
        "ta": f"பின்கோடு {pincode} சேவை கிடைப்பை தற்போது சரிபார்க்க முடியவில்லை. முகவரியை இன்னும் புதுப்பிக்கவில்லை; எங்கள் ஆதரவு குழு சரிபார்த்து உங்களைத் தொடர்பு கொள்ளும்.",
    }[lang]


def prepaid_link_pending_msg(lang: str, awb: str) -> str:
    return {
        "en": f"Your order {awb} has been switched to prepaid, but the payment link hasn't arrived yet. Our ops team has been notified and will send you the official payment link shortly.",
        "hinglish": f"Aapka order {awb} prepaid mein switch ho gaya hai, par payment link abhi generate nahi hua hai. Hamari ops team ko inform kar diya hai; woh jald hi official link bhejengi.",
        "hi": f"आपका ऑर्डर {awb} प्रीपेड में बदल दिया गया है, लेकिन भुगतान लिंक अभी प्राप्त नहीं हुआ है। हमारी ऑप्स टीम को सूचित कर दिया गया है और वे जल्द ही आधिकारिक लिंक भेजेंगी।",
        "ta": f"உங்கள் ஆர்டர் {awb} ஆன்லைன் கட்டணமாக மாற்றப்பட்டுள்ளது, ஆனால் கட்டண இணைப்பு இன்னும் கிடைக்கவில்லை. எங்கள் ஆதரவு குழுவிற்கு தெரிவிக்கப்பட்டுள்ளது; விரைவில் அதிகாரப்பூர்வ இணைப்பு அனுப்பப்படும்.",
    }[lang]
