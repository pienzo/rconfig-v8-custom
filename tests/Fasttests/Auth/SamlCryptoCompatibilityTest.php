<?php

use LightSaml\Context\Model\DeserializationContext;
use LightSaml\Context\Model\SerializationContext;
use LightSaml\Credential\KeyHelper;
use LightSaml\Credential\X509Certificate;
use LightSaml\Error\LightSamlSecurityException;
use LightSaml\Model\XmlDSig\SignatureWriter;
use LightSaml\Model\XmlDSig\SignatureXmlReader;
use phpseclib3\Crypt\PublicKeyLoader;
use phpseclib3\File\ASN1;
use RobRichards\XMLSecLibs\XMLSecurityKey;

// The runtime must use the native, patched 3.x ASN.1 API required by XMLSecLibs.
test('native asn1 parsing and mapping remain available', function () {
    $decoded = ASN1::decodeBER("\x30\x03\x02\x01\x01");
    $mapping = ['type' => ASN1::TYPE_SEQUENCE, 'children' => ['number' => ['type' => ASN1::TYPE_INTEGER]]];
    $mapped = ASN1::asn1map($decoded[0], $mapping);

    expect((string) $mapped['number'])->toBe('1');
});

test('signed synthetic saml assertions reject altered data and unrelated certificates', function () {
    $identity = function (): array {
        $key = openssl_pkey_new(['private_key_type' => OPENSSL_KEYTYPE_RSA, 'private_key_bits' => 2048]);
        expect($key)->not->toBeFalse();
        $csr = openssl_csr_new(['commonName' => 'synthetic-idp.invalid'], $key, ['digest_alg' => 'sha256']);
        expect($csr)->not->toBeFalse();
        $cert = openssl_csr_sign($csr, null, $key, 1, ['digest_alg' => 'sha256']);
        expect($cert)->not->toBeFalse();
        expect(openssl_x509_export($cert, $pem))->toBeTrue();
        expect(openssl_pkey_export($key, $private))->toBeTrue();

        return [$private, (new X509Certificate())->loadPem($pem)];
    };
    $verify = function (string $xml, X509Certificate $cert): bool {
        $document = new DOMDocument;
        expect($document->loadXML($xml, LIBXML_NONET))->toBeTrue();
        $signature = $document->getElementsByTagNameNS('http://www.w3.org/2000/09/xmldsig#', 'Signature')->item(0);
        expect($signature)->toBeInstanceOf(DOMElement::class);
        $reader = new SignatureXmlReader;
        $reader->deserialize($signature, new DeserializationContext($document));

        return $reader->validate(KeyHelper::createPublicKey($cert));
    };
    [$private, $certificate] = $identity();
    [, $otherCertificate] = $identity();
    $document = new DOMDocument;
    expect($document->loadXML('<saml:Assertion xmlns:saml="urn:oasis:names:tc:SAML:2.0:assertion" ID="_synthetic1"><saml:Issuer>synthetic-idp.invalid</saml:Issuer><saml:Subject><saml:NameID>synthetic-user</saml:NameID></saml:Subject></saml:Assertion>', LIBXML_NONET))->toBeTrue();
    $writer = SignatureWriter::createByKeyAndCertificate($certificate, KeyHelper::createPrivateKey($private, null, false, XMLSecurityKey::RSA_SHA256));
    $writer->serialize($document->documentElement, new SerializationContext($document));
    $xml = $document->saveXML();

    expect($verify($xml, $certificate))->toBeTrue();
    expect(fn () => $verify(str_replace('synthetic-user', 'different-user', $xml), $certificate))->toThrow(LightSamlSecurityException::class);
    expect(fn () => $verify($xml, $otherCertificate))->toThrow(LightSamlSecurityException::class);

    $rsa = PublicKeyLoader::load($private)->withHash('sha256');
    $signed = $rsa->sign('synthetic verification');
    expect($rsa->getPublicKey()->verify('synthetic verification', $signed))->toBeTrue();
});
