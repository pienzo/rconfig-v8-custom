<?php
declare(strict_types=1);

use LightSaml\Context\Model\DeserializationContext;
use LightSaml\Context\Model\SerializationContext;
use LightSaml\Credential\KeyHelper;
use LightSaml\Credential\X509Certificate;
use LightSaml\Error\LightSamlSecurityException;
use LightSaml\Model\XmlDSig\SignatureWriter;
use LightSaml\Model\XmlDSig\SignatureXmlReader;
use RobRichards\XMLSecLibs\XMLSecurityKey;

require getcwd().'/vendor/autoload.php';

function check(bool $result, string $label): void {
    if (!$result) throw new RuntimeException($label.' failed');
    echo $label."=PASS\n";
}
function syntheticIdentity(): array {
    $key = openssl_pkey_new(['private_key_type'=>OPENSSL_KEYTYPE_RSA, 'private_key_bits'=>2048]);
    if ($key === false) throw new RuntimeException('RSA fixture generation failed');
    $csr = openssl_csr_new(['commonName'=>'synthetic-idp.invalid'], $key, ['digest_alg'=>'sha256']);
    if ($csr === false) throw new RuntimeException('CSR fixture generation failed');
    $cert = openssl_csr_sign($csr, null, $key, 1, ['digest_alg'=>'sha256']);
    if ($cert === false || !openssl_x509_export($cert, $pem) || !openssl_pkey_export($key, $private)) throw new RuntimeException('Certificate fixture generation failed');
    return [$private, (new X509Certificate())->loadPem($pem)];
}
function readSignature(string $xml, X509Certificate $cert): bool {
    $doc = new DOMDocument();
    if (!$doc->loadXML($xml, LIBXML_NONET)) throw new RuntimeException('Synthetic XML parse failed');
    $signature = $doc->getElementsByTagNameNS('http://www.w3.org/2000/09/xmldsig#', 'Signature')->item(0);
    if (!$signature instanceof DOMElement) throw new RuntimeException('No signature');
    $reader = new SignatureXmlReader();
    $reader->deserialize($signature, new DeserializationContext($doc));
    return $reader->validate(KeyHelper::createPublicKey($cert));
}
function refused(string $xml, X509Certificate $cert, string $label): void {
    try {
        $valid = readSignature($xml, $cert);
    } catch (LightSamlSecurityException $e) {
        check(true, $label);
        return;
    }
    check(!$valid, $label);
}
[$private,$cert] = syntheticIdentity();
[, $otherCert] = syntheticIdentity();
$doc = new DOMDocument();
$doc->loadXML('<saml:Assertion xmlns:saml="urn:oasis:names:tc:SAML:2.0:assertion" ID="_synthetic1"><saml:Issuer>synthetic-idp.invalid</saml:Issuer><saml:Subject><saml:NameID>synthetic-user</saml:NameID></saml:Subject></saml:Assertion>', LIBXML_NONET);
$writer = SignatureWriter::createByKeyAndCertificate($cert, KeyHelper::createPrivateKey($private, null, false, XMLSecurityKey::RSA_SHA256));
$writer->serialize($doc->documentElement, new SerializationContext($doc));
$xml = $doc->saveXML();
check(is_string($xml) && readSignature($xml,$cert), 'SAML_RSA_SHA256_SIGN_VERIFY');
refused(str_replace('synthetic-user','different-user',$xml),$cert,'SAML_TAMPERED_PAYLOAD_REFUSED');
refused($xml,$otherCert,'SAML_WRONG_CERTIFICATE_REFUSED');
// Only synthetic credentials. Exercise the shim's real RSA sign/verify API.
$rsa=\phpseclib3\Crypt\PublicKeyLoader::load($private)->withHash('sha256');
$signed=$rsa->sign('synthetic verification');
check($rsa->getPublicKey()->verify('synthetic verification',$signed),'PHPSECLIB_RSA_COMPATIBILITY');
