# Meta MMS Tigrinya

This release uses the Tigrigna checkpoint `facebook/mms-tts-tir` from Meta's Massively Multilingual Speech project, revision `cd216946d4d313dc9083f492d9e7dba151dbd90e`.

The model weights are licensed under Creative Commons Attribution NonCommercial 4.0 International (CC BY-NC 4.0): https://creativecommons.org/licenses/by-nc/4.0/

Model source and attribution: https://huggingface.co/facebook/mms-tts-tir

Paper: Vineel Pratap et al., Scaling Speech Technology to 1,000+ Languages, 2023: https://arxiv.org/abs/2305.13516

Weights are unmodified. Barnaba changes inference speaking rate to 1.3 and retains the Uroman romanizer between requests.

Building this optional image downloads the weights at the pinned revision. Enable it only when your intended use is permitted by the model license. The weights are distributed by Meta separately from the Barnaba source code.
